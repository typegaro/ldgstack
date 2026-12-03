#!/usr/bin/env python3
"""Manage specification implementation records under implementation/."""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable

from tracker import brief as briefs
from tracker import capacity, ci, deps, fixround, queues, supervise, toolkit
from tracker import paths as lanes
from tracker import plan as plans
from tracker import requirements as spec_requirements
from tracker import workspace
from tracker.model import (
    BUG_TRANSITIONS, CHECK_RESULTS, HANDOFFS, RISK_TIERS, ROLES, SEVERITIES,
    bump_generation, find_item, gate_errors, generation, generation_has_work, invalidate_item, latest_checks, next_id, not_run_checks, now,
    open_blockers, open_questions, open_tool_gaps, parent_attested, parent_status, require_confirmation, require_role,
    review_passes, review_skip_errors, spec_matches, touch,
)
from tracker.store import (
    TrackerError, digest, feature_name, find_root, load, load_all, project_lock, record_path, remove, save, spec_path, write_atomic,
)
from tracker.workspace import QUEUES
from tracker.render import markdown

Record = dict[str, Any]
BUG_FIELDS = ("spec_ref", "environment", "reproduction", "expected", "actual", "evidence")
GATES = ("ready-test", "acceptance")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage specification implementation records")
    parser.add_argument("--json", action="store_true", help="emit one compact JSON result")
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="create the active record for a specification")
    init.add_argument("spec")
    init.add_argument("--title")
    init.add_argument("--parent-confirmed", action="store_true")
    init.add_argument("--user-decision", help="start before depends_on/amends are accepted (the user's words)")
    init.add_argument("--early", action="store_true",
                      help="start while every unaccepted dependency is in progress or startable; batches gate on `**Requires:**`, acceptance on all of them")
    status = commands.add_parser("status", help="summarize one or all active records")
    status.add_argument("feature", nargs="?")
    commands.add_parser("list", help="summarize all active records")

    requirement = group(commands, "requirement")
    add = command(requirement, "add", confirmed=True)
    add.add_argument("--spec-ref", required=True)
    add.add_argument("--verification", required=True)
    imported = command(requirement, "import", confirmed=True, help="add one requirement per R<n> bullet of the spec")
    imported.add_argument("--include-amended", action="store_true", help="no-op: requirements the spec replaces/amends/removes are imported by default")
    imported.add_argument("--exclude-amended", action="store_true", help="skip requirements the spec replaces/amends/removes (spec-sync keeps this choice)")
    command(requirement, "list")
    implemented = command(requirement, "implemented", item=True, confirmed=True)
    implemented.add_argument("--evidence", required=True)
    implemented.add_argument("--location", default="")
    implemented.add_argument("--evidence-from", metavar="CHECK", help="parent light path: an existing passed check covers it")
    tested = command(requirement, "tested", item=True, confirmed=True)
    tested.add_argument("--evidence", required=True)
    tested.add_argument("--evidence-from", metavar="CHECK", help="parent light path: an existing passed tester check covers it")

    command(group(commands, "file"), "add").add_argument("path")

    checks = group(commands, "check")
    check = command(checks, "add", confirmed=True)
    check.add_argument("--name", required=True)
    check.add_argument("--method", required=True)
    check.add_argument("--result", choices=CHECK_RESULTS, required=True)
    check.add_argument("--evidence", required=True)
    check.add_argument("--as", dest="as_role", choices=("reviewer", "tester"), help="during parallel verify (ready_for_verify): the role you act as")
    waive = command(checks, "waive", confirmed=True)
    waive.add_argument("name")
    waive.add_argument("--reason", required=True)
    waive.add_argument("--user-decision", required=True)

    bugs = group(commands, "bug")
    bug_add = command(bugs, "add")
    bug_add.add_argument("--title", required=True)
    bug_add.add_argument("--severity", choices=SEVERITIES, required=True)
    for name in BUG_FIELDS:
        bug_add.add_argument(f"--{name.replace('_', '-')}", required=True)
    bug_add.add_argument("--parent-confirmed", action="store_true", help="the parent files a finding (e.g. the final whole-codebase review)")
    bug_add.add_argument("--found-by", help="with --parent-confirmed: who found it (e.g. final-review); recorded for the retro")
    bug_add.add_argument("--as", dest="as_role", choices=("reviewer", "tester"), help="during parallel verify (ready_for_verify): the role you act as")
    proof = bug_add.add_mutually_exclusive_group()
    proof.add_argument("--ran", action="store_true", help="you ran --reproduction against the real code and --actual is its output (the finding can block)")
    proof.add_argument("--unproven", action="store_true", help="found by reading, not by a run: filed as a follow-up unless high or critical")
    proof.add_argument("--preexisting", action="store_true", help="main already has it and the change neither copies nor newly reaches it: filed as a follow-up")
    command(bugs, "assign", item=True).add_argument("--fixer", required=True)
    fixed = command(bugs, "fixed", item=True)
    fixed.add_argument("--fix", required=True)
    fixed.add_argument("--regression", required=True)
    command(bugs, "verify", item=True).add_argument("--retest", required=True)
    command(bugs, "reopen", item=True).add_argument("--evidence", required=True)
    close = command(bugs, "close", item=True, confirmed=True)
    close.add_argument("--reason", required=True)
    close.add_argument("--user-decision", required=True)
    follow = command(bugs, "follow-up", item=True, confirmed=True,
                     help="move a low bug (medium with --user-decision) out of the acceptance gate into the follow-up list")
    follow.add_argument("--reason", required=True)
    follow.add_argument("--user-decision")
    commands.add_parser("follow-ups", help="bugs moved to follow-up, in active and archived records")
    risk = command(commands, "risk", confirmed=True, help="high: fresh reviewer every round; normal: one full review, then the fix diff")
    risk.add_argument("tier", choices=RISK_TIERS)

    trees = group(commands, "worktree")
    create = command(trees, "create", confirmed=True, help="add <repo>/<branch> checkouts for this spec (workspace.json)")
    create.add_argument("--repos", nargs="+", help="default: the repos the plan's ownership names, else every repo")
    create.add_argument("--base", help="branch to start from; default: an unmerged dependency's branch, else main")
    trees.add_parser("status", help="every spec worktree: changes, commits ahead of main, merged").add_argument("feature", nargs="?")
    command(trees, "merge", confirmed=True, help="merge the spec's branches into <repo>/main (after the acceptance gate)")
    drop = command(trees, "remove", confirmed=True, help="remove the spec's checkouts and merged branches")
    drop.add_argument("--force", action="store_true", help="also unmerged or dirty checkouts (needs --user-decision)")
    drop.add_argument("--user-decision")

    blockers = group(commands, "blocker")
    blocker_add = command(blockers, "add")
    blocker_add.add_argument("--summary", required=True)
    blocker_add.add_argument("--report", required=True)
    command(blockers, "resolve", item=True, confirmed=True).add_argument("--resolution", required=True)

    gaps = group(commands, "tool-gap")
    gap_add = command(gaps, "add", help="record a missing test capability (tester or reviewer)")
    gap_add.add_argument("--capability", required=True, help="taxonomy capability, e.g. fe.inspect or ext.mock.oauth")
    gap_add.add_argument("--requirement", action="append", required=True, metavar="REQ-x", help="requirement it blocks (repeatable)")
    gap_add.add_argument("--why", required=True, help="what cannot be tested without it")
    gap_add.add_argument("--parent-confirmed", action="store_true", help="parent fallback: record a gap from any role (e.g. a toolkit requirement routed to the toolsmith)")
    gap_resolve = gap_item(gaps, "resolve", "mark a gap resolved by a verified toolkit tool (toolsmith)")
    gap_resolve.add_argument("--tool", required=True)
    gap_resolve.add_argument("--evidence", default="", help="what the tool now covers")
    gap_defer = gap_item(gaps, "defer", "defer a gap with a recorded user decision (parent)")
    gap_defer.add_argument("--reason", required=True)
    gap_defer.add_argument("--user-decision", required=True)
    gap_defer.add_argument("--parent-confirmed", action="store_true")
    gap_list = gaps.add_parser("list", help="tool gaps of one or all active records")
    gap_list.add_argument("feature", nargs="?")
    gap_list.add_argument("--open", action="store_true", help="only open gaps")

    kit = group(commands, "toolkit")
    listed = kit.add_parser("list", help="registered tools (stale = unverified since last change)")
    listed.add_argument("--capability")
    listed.add_argument("--feature", help="the tools as this spec sees them (its own changes included)")
    kit.add_parser("summary", help="one line per tool, for delegation prompts").add_argument("--feature")
    for name in ("add", "update"):
        tool = kit.add_parser(name, help=f"{name} a toolkit tool (toolsmith or implementer)")
        tool.add_argument("name")
        required = name == "add"
        tool.add_argument("--capability", action="append", required=required, help="taxonomy capability (repeatable; replaces the list on update)")
        tool.add_argument("--command", dest="entry", required=required, help="how agents invoke it")
        tool.add_argument("--location", required=required, help="project-relative path, e.g. be/cmd/fake-oauth or fe/tools/fe-drive")
        tool.add_argument("--smoke", required=required, help="smoke command run from the project root by toolkit verify")
        tool.add_argument("--owner-spec", required=required, help="spec that owns the tool, e.g. 0019")
        tool.add_argument("--mode", choices=toolkit.MODES, required=required)
        tool.add_argument("--guard", help="mutating tools: how it refuses the dev database unless explicitly targeted")
        tool.add_argument("--description")
        tool.add_argument("--feature", help=FEATURE_TOOLKIT)
    verify = kit.add_parser("verify", help="run smoke tests; fails if any fails")
    verify.add_argument("names", nargs="*")
    verify.add_argument("--timeout", type=int, default=toolkit.SMOKE_TIMEOUT)
    verify.add_argument("--feature", help="worktree mode: run the smokes in this spec's checkouts (default: <repo>/main); the result is the spec's own")
    retire = kit.add_parser("remove", help="unregister a tool")
    retire.add_argument("name")
    retire.add_argument("--reason", required=True)
    retire.add_argument("--feature", help=FEATURE_TOOLKIT)

    handoff = command(commands, "handoff", confirmed=True)
    handoff.add_argument("--to", choices=ROLES, required=True)
    handoff.add_argument("--completed", help="required unless --question")
    handoff.add_argument("--remaining", help="required unless --question")
    handoff.add_argument("--checks-not-run", default="None")
    handoff.add_argument("--user-decision", help="to implementer before depends_on/amends are accepted (the user's words)")
    handoff.add_argument("--question", help="--to parent: ask the parent instead of improvising; sets needs_answer")
    handoff.add_argument("--reason", help="with --parent-confirmed: why the implementer may start without a plan")
    handoff.add_argument("--as", dest="as_role", choices=("reviewer", "tester"), help="during parallel verify (ready_for_verify): the role you act as")
    handoff.add_argument("--light", metavar="REASON", help="fixer -> tester without a fresh review: only low bugs, a small or "
                                                          "test/config/docs-only diff, nothing sensitive (worktree mode)")

    plan = group(commands, "plan")
    plan_add = command(plan, "add", confirmed=True, help="store a plan (planner, or parent) from a file or - for stdin")
    plan_add.add_argument("--from", dest="source", required=True, metavar="FILE|-")
    plan_show = command(plan, "show", help="print the latest plan, or one batch with its ownership")
    plan_show.add_argument("--batch", type=int, metavar="N")
    plan_show.add_argument("--version", type=int, metavar="V")
    answer = command(commands, "answer", help="answer the open question (parent); --replan routes to the planner")
    answer.add_argument("--text", required=True)
    answer.add_argument("--replan", action="store_true", help="design question: send the record to the planner")

    assign = command(commands, "assign", confirmed=True, help="set the paths the next agent for this record may edit (parent)")
    assign.add_argument("--role", choices=[role for role in ROLES if role != "parent"])
    lane = assign.add_mutually_exclusive_group()
    lane.add_argument("--paths", nargs="+", metavar="GLOB", help="project-relative globs (** crosses directories)")
    lane.add_argument("--read-only", action="store_true", help="the agent may edit nothing in the project")
    lane.add_argument("--release", action="store_true", help="end this record's active assignments (or only --assignment ID)")
    assign.add_argument("--assignment", metavar="ID", help="with --release: end only this assignment (e.g. one parallel executor)")
    assign.add_argument("--parallel", action="store_true",
                        help="implementer: keep this spec's other active executor lanes (lanes must be disjoint); one per plan batch")
    lane.add_argument("--from-plan", action="store_true", help="use the latest plan's ownership globs")
    assign.add_argument("--batch", type=int, metavar="N", help="with --from-plan on an early record: the plan batch the lane is for")
    assign.add_argument("--carve", action="append", metavar="GLOB", help="take this narrow glob out of another spec's active lane (--from) and grant it here (repeatable)")
    assign.add_argument("--from", dest="carve_from", metavar="ASSIGNMENT", help="with --carve: the other spec's active assignment that gives up the glob")
    assign.add_argument("--alongside", action="store_true",
                        help="--role toolsmith while the fixer works: keep the fixer's lane (lanes must be disjoint); the toolsmith ends with `join`")
    joined = command(commands, "join", help="end a side toolsmith's work, or (--assignment) one executor's batch lane; the agent's last command")
    joined.add_argument("--completed", required=True)
    joined.add_argument("--assignment", metavar="ID", help="an executor ending its batch: release only this lane (parallel siblings keep theirs)")
    assign.add_argument("--user-decision", help="early record: run a batch before its required specs are accepted (the user's words, with --parent-confirmed)")
    assign.add_argument("--slot-class", metavar="CLASS", help="reviewer or tester: the resource class its queue slot needs (workspace.json slots)")
    commands.add_parser("claim", help="first command of a brief: binds this agent to its assignment (the hook records it)").add_argument("assignment")
    brief = command(commands, "brief", help="print the delegation prompt for the record's current role")
    brief.add_argument("--role", required=True, choices=[role for role in ROLES if role != "parent"])
    brief.add_argument("--batch", metavar="N|REQ-a..REQ-b", help="implementer batch: a plan batch number or a requirement range")
    brief.add_argument("--final-batch", action="store_true")
    brief.add_argument("--parent-confirmed", action="store_true", help="allow an unbatched or unplanned implementer brief")
    brief.add_argument("--user-decision", help="early record: brief a batch before its required specs are accepted (the user's words, with --parent-confirmed)")
    brief.add_argument("--fresh", action="store_true", help="release the role's active assignment and issue a new one (same paths) for a fresh agent; "
                       "automatic when an agent already claimed it")

    gate_parser = commands.add_parser("gate", help="gate <feature> ready-test|acceptance")
    gate_parser.add_argument("feature")
    gate_parser.add_argument("gate", choices=GATES)
    overlap = commands.add_parser("overlap", help="changed files shared by active records")
    overlap.add_argument("--plans", action="store_true", help="compare planned ownership globs and active lanes instead of changed files")
    overlap.add_argument("--depth", type=int, default=0, help="compare the first N path components (0: whole paths)")
    command(commands, "spec-check")
    command(commands, "spec-sync", confirmed=True).add_argument("--reason", required=True)
    command(commands, "archive", confirmed=True)
    reopen = command(commands, "restore", confirmed=True)
    reopen.add_argument("--touches", nargs="+", metavar="REQ",
                        help="a narrow defect: reset only these requirements; the rest keep their implementation and test evidence")
    retire = command(commands, "abandon", confirmed=True,
                     help="retire a record whose spec won't be implemented as written (split or replaced); kept in implementation/abandoned/")
    retire.add_argument("--reason", required=True)
    retire.add_argument("--user-decision", required=True)
    retire.add_argument("--superseded-by", type=int, action="append", default=[], metavar="ID", help="the spec(s) that take over (repeatable)")

    prs = group(commands, "pr")
    opened = command(prs, "open", help="writer's handoff to review in worktree mode: commits on the branch, no conflict with main, "
                                       "project PR checks, fast CI; then hands off to the reviewer")
    opened.add_argument("--completed", required=True)
    opened.add_argument("--remaining", required=True)
    opened.add_argument("--checks-not-run", default="None")
    opened.add_argument("--light", metavar="REASON", help="a fixer's light round: straight to retest (see `handoff --light`)")
    shown = prs.add_parser("status", help="open PRs re-checked against current main (conflicts, PR checks), fast CI, queue place")
    shown.add_argument("feature", nargs="?")
    shown.add_argument("--json", dest="json_after", action="store_true")
    returned = command(prs, "return", confirmed=True, help="send a PR that conflicts with main to the fixer with a conflict bug (parent)")
    returned.add_argument("--reason", help="default: the conflicts and findings of the last re-check")

    run_ci = command(group(commands, "ci"), "run", confirmed=True, help="run a workspace.json ci tier on the spec's branch; records check ci-<tier>")
    run_ci.add_argument("--tier", default="fast")

    queue = group(commands, "queue")
    queue.add_parser("status", help="review, test and merge queues: slots, holders, waiting order; running agents").add_argument(
        "--json", dest="json_after", action="store_true")
    wait = queue.add_parser("wait", help="block until the caller's item holds a slot, then print it (run it as a background command)")
    wait.add_argument("queue", choices=QUEUES)
    wait.add_argument("--feature", help="default: the next granted item nobody has claimed yet")
    wait.add_argument("--timeout", metavar="D", help="give up after D (seconds, or 30m, 2h); default: wait forever")
    held = queue.add_parser("hold", help="take a slot of a class while a command runs (an executor's stack E2E), then free it")
    held.add_argument("queue", choices=("review", "test"))
    held.add_argument("--feature", required=True)
    held.add_argument("--class", dest="slot_class", help="resource class from workspace.json slots (default: the queue's first)")
    held.add_argument("--run", required=True, metavar="COMMAND", help="shell command, run from the current directory")
    held.add_argument("--timeout", metavar="D", help="give up waiting after D; default: wait forever")
    added = queue.add_parser("add", help="add a record to a queue (merge: after gate acceptance), or set its class or priority")
    added.add_argument("queue", choices=QUEUES)
    added.add_argument("feature")
    added.add_argument("--class", dest="slot_class", help="resource class from workspace.json slots")
    added.add_argument("--priority", type=int, default=0, help="higher goes first (a retest is queued at 1)")
    added.add_argument("--parent-confirmed", action="store_true")
    ran = queue.add_parser("run", help="merge the next queued spec: merge main in, fast CI, fast-forward main, archive, re-check open PRs")
    ran.add_argument("queue", choices=("merge",))
    ran.add_argument("--parent-confirmed", action="store_true")

    commands.add_parser("next", help="the parent's one command: advance every spec, then list the actions that need you (launch agents with briefs, answer, ask the user, merge)")
    commands.add_parser("merge", help="merge the next accepted spec in the merge queue (run it as a background command)")
    commands.add_parser("capacity", help="the machine's free memory and load, and how many more runs each auto slot class allows now")
    stalled = commands.add_parser("stuck", help="active assignments with no claim, record write, or commit past their role's usual run time")
    stalled.add_argument("--role", choices=[role for role in ROLES if role != "parent"])
    decisions = commands.add_parser("decision", help="the program's append-only decision log; calls waiting on the user").add_subparsers(
        dest="action", required=True)
    logged = decisions.add_parser("add", help="log a decision the parent made alone, or (--waiting) a call only the user can make")
    logged.add_argument("--feature", help="the spec it concerns (omit for program-wide decisions)")
    logged.add_argument("--phase", default="run", help="the phase or workstream")
    logged.add_argument("--decision", required=True, help="what was chosen or done, one line")
    logged.add_argument("--why", required=True, help="the reason in plain words")
    logged.add_argument("--evidence", required=True, help="a pointer that proves it: check name, commit, file:line, log path")
    logged.add_argument("--result", default="", help="outcome or predicate state")
    logged.add_argument("--waiting", action="store_true", help="a call only the user can make (irreversible, product, or preference)")
    logged.add_argument("--pick", help="with --waiting: your recommendation")
    logged.add_argument("--risk", help="with --waiting: what could go wrong, and what cannot be undone")
    listed = decisions.add_parser("list", help="decisions, and the calls still waiting on the user")
    listed.add_argument("--feature")
    listed.add_argument("--waiting", action="store_true")
    resolved = decisions.add_parser("resolve", help="record the user's answer to a waiting call")
    resolved.add_argument("id")
    resolved.add_argument("--answer", required=True, help="the user's words")
    ui = commands.add_parser("ui", help="serve the read-only dashboard on localhost")
    ui.add_argument("--port", type=int, default=8733)
    ui.add_argument("--host", default="127.0.0.1")
    ui.add_argument("--no-open", action="store_true", help="don't open a browser")
    return parser


def group(commands: Any, name: str) -> Any:
    return commands.add_parser(name).add_subparsers(dest="action", required=True)


def command(parent: Any, name: str, item: bool = False, confirmed: bool = False, help: str | None = None) -> argparse.ArgumentParser:
    parser = parent.add_parser(name, help=help)
    parser.add_argument("feature")
    if item:
        parser.add_argument("id")
    if confirmed:
        parser.add_argument("--parent-confirmed", action="store_true")
    return parser


def gap_item(parent: Any, name: str, help: str) -> argparse.ArgumentParser:
    parser = parent.add_parser(name, help=help)
    parser.add_argument("first", metavar="feature|gap-id")
    parser.add_argument("second", metavar="gap-id", nargs="?")
    return parser


def summary(record: Record, root: Path | None = None) -> Record:
    requirements = record["requirements"]
    early: Record = {}
    if record.get("early"):
        waiting = deps.unaccepted(root, record.get("blocked_on") or []) if root is not None else list(record.get("blocked_on") or [])
        early = {"early": True, "blocked_on": record.get("blocked_on") or [], "blocked_on_pending": waiting}
    return {
        **early,
        "feature": record["feature"], "status": record["status"], "current_role": record["current_role"],
        **({"side_role": record["side_role"]} if record.get("side_role") else {}),
        "risk": record.get("risk", "normal"),
        **({"branch": record["worktree"]["branch"]} if record.get("worktree") else {}),
        "generation": generation(record),
        "requirements": {
            "total": len(requirements),
            "implemented": sum(item["implemented"] for item in requirements),
            "tested": sum(item["tested"] for item in requirements),
        },
        "bugs": {status: sum(item["status"] == status for item in record["bugs"]) for status in sorted({item["status"] for item in record["bugs"]})},
        "open_blockers": len(open_blockers(record)), "open_tool_gaps": len(open_tool_gaps(record)),
        "open_questions": [f"{item['id']} ({item['role']}): {item['text']}" for item in open_questions(record)],
        "plan_version": (plans.latest(record) or {}).get("version"),
        **({"plan_stale": plans.stale_text(plans.latest(record))} if plans.stale_text(plans.latest(record)) else {}),
        "checks_not_run": not_run_checks(record), "pending": pending_steps(record, root),
        "updated_at": record["updated_at"],
    }


def pending_steps(record: Record, root: Path | None) -> list[str]:
    """Bookkeeping the parent owes after a spec edit (`spec edit` changes the hash; spec-sync then needs an import)."""
    steps = []
    if root is not None and (root / record["specification"]["path"]).is_file() and not spec_matches(root, record):
        steps.append(f"tracker spec-sync {record['feature']} --reason \"...\" --parent-confirmed")
    if record.get("import_pending"):
        steps.append(f"tracker requirement import {record['feature']} --parent-confirmed")
    return steps


def edit(root: Path, feature: str, roles: set[str], change: Callable[[Record], None]) -> Record:
    record = load(root, feature)
    require_role(record, roles)
    change(record)
    touch(record)
    save(root, record)
    return summary(record, root)


def initialize(root: Path, args: argparse.Namespace) -> Record:
    spec = spec_path(root, args.spec)
    feature = feature_name(args.spec)
    if record_path(root, feature).exists():
        raise TrackerError("active implementation record already exists")
    if record_path(root, feature, archived=True).exists():
        raise TrackerError("record is archived; use restore to reopen it")
    timestamp = now()
    record = {
        "schema_version": 1, "managed_by": "spec_tracker.py", "feature": feature,
        "title": args.title or feature.replace("-", " ").title(),
        "specification": {"path": spec.relative_to(root).as_posix(), "sha256": digest(spec), "history": []},
        "status": "new", "current_role": "parent", "generation": 1,
        "created_at": timestamp, "updated_at": timestamp,
        "requirements": [], "changed_files": [], "checks": [], "bugs": [], "blockers": [],
        "handoff": {"completed": "", "remaining": "", "checks_not_run": "", "next_role": ""},
    }
    if spec.name in deps.deferred_names(root):
        raise TrackerError(f"{spec.name} is deferred; `spec undefer <id> --parent-confirmed` first")
    waiting = deps.pending(root, spec)
    if args.early and waiting and deps.early_startable(root, spec):
        record["early"], record["blocked_on"] = True, [deps.spec_id(name) for name in waiting]
    else:
        if args.early and waiting and not (args.parent_confirmed and args.user_decision):
            raise TrackerError(f"--early needs every unaccepted dependency ({', '.join(waiting)}) to be in progress or startable; "
                               f"otherwise only with the user's decision: --parent-confirmed --user-decision \"<the user's words>\"")
        start_guard(root, record, args.parent_confirmed, args.user_decision, "init")
    save(root, record)
    return summary(record, root)


def start_guard(root: Path, record: Record, confirmed: bool, decision: str | None, during: str) -> None:
    spec = root / record["specification"]["path"]
    if record.get("early") and {deps.spec_id(name) for name in deps.pending(root, spec)} <= set(record.get("blocked_on") or []):
        return  # early start: batches and acceptance gate on blocked_on instead
    try:
        deps.guard(root, record, root / record["specification"]["path"], confirmed, decision, during, now())
    except ValueError as error:
        raise TrackerError(str(error)) from error


REQUIREMENT_ROLES = {"add": {"parent"}, "import": {"parent"}, "implemented": {"implementer"}, "tested": {"tester"}}
# Roles whose passed check may back a parent-attested requirement (the light path).
ATTEST_ROLES = {"implemented": {"implementer", "fixer", "reviewer", "tester", "toolsmith"}, "tested": {"tester"}}


def parent_roles(confirmed: bool) -> set[str]:
    """With --parent-confirmed, the parent may add requirements while the record is in any role."""
    return set(ROLES) if confirmed else {"parent"}


def new_requirement(record: Record, spec_ref: str, verification: str, origin: str = "manual", origin_spec: int | None = None) -> Record:
    return {
        "id": next_id(record["requirements"] + record.get("retired_requirements", []), "REQ-"), "spec_ref": spec_ref,
        "implementation": "", "verification": verification,
        "implemented": False, "implementation_evidence": "", "tested": False, "test_evidence": "",
        "added_at": now(), "added_during_role": record["current_role"], "generation": generation(record),
        "origin": origin, **({"origin_spec": origin_spec} if origin_spec is not None else {}),
    }


def attest(record: Record, item: Record, action: str, check_name: str) -> None:
    require_role(record, {"parent"})
    latest = {entry["name"]: entry for entry in latest_checks(record)}.get(check_name)
    if latest is None or latest["result"] != "passed":
        raise TrackerError(f"--evidence-from needs a check whose latest result is passed: {check_name}")
    if latest.get("role") not in ATTEST_ROLES[action]:
        raise TrackerError(f"--evidence-from for {action} needs a check recorded by {', '.join(sorted(ATTEST_ROLES[action]))}")
    if action == "tested" and latest["at"] < item.get("implemented_at", ""):
        raise TrackerError("--evidence-from check ran before the requirement was implemented")
    item.setdefault("parent_attested", {})[action] = {"check": check_name, "check_role": latest["role"], "check_at": latest["at"], "at": now()}


def testability_tools(root: Path, item: Record, evidence: str, record: Record | None = None) -> list[Record]:
    """A `## Testability` requirement is a reusable tool: the evidence names the registered toolkit tool (or the inspect tool)
    whose smoke passed, its smoke check, and its `--help`. One-off scripts and test procedures are not registered tools."""
    tools = toolkit.effective(root, record)["tools"]
    named = [tool for tool in tools if re.search(rf"(?<![\w.-]){re.escape(tool['name'])}(?![\w-])", evidence)]
    example = (f'--evidence "tool <name> (`<invocation>`); --help documents it; smoke: toolkit verify <name> passed"; registered: '
               f"{', '.join(tool['name'] for tool in tools) or 'none'}")
    if not named:
        raise TrackerError(f"{item['id']} ({item['spec_ref']}) is a Testability requirement: the evidence must name the toolkit tool or "
                           f"inspect tool it added or changed and its smoke check; one-off scripts and test procedures don't count. Register it (`toolkit add|update ... --feature <feature>`), run `toolkit verify <name> --feature <feature>`, then {example}")
    stale = [tool["name"] for tool in named if toolkit.stale(tool)]
    if stale:
        raise TrackerError(f"{item['id']}: no passing smoke run since the last change of {', '.join(stale)}; run `toolkit verify {' '.join(stale)} --feature <this spec's feature>` first (--feature runs the smoke against the spec's worktree, not dev)")
    if not re.search(r"\b(smoke|verify)\b", evidence, re.IGNORECASE) or "--help" not in evidence:
        raise TrackerError(f"{item['id']}: name the smoke check and the tool's `--help` in the evidence too; {example}")
    return [{"name": tool["name"], "smoke": tool.get("smoke", ""), "verified_at": tool.get("verified_at", "")} for tool in named]


def requirement(root: Path, args: argparse.Namespace) -> Any:
    if args.action == "list":
        # Deliberately omits implementation evidence so testers can plan from the spec alone.
        return [
            {key: item[key] for key in ("id", "spec_ref", "verification", "implemented", "tested")}
            for item in load(root, args.feature)["requirements"]
        ]
    if args.action == "import":
        return import_requirements(root, args)
    light = args.action in ATTEST_ROLES and (args.parent_confirmed or args.evidence_from)
    if light and not (args.parent_confirmed and args.evidence_from):
        raise TrackerError("the parent light path needs both --parent-confirmed and --evidence-from <check>")

    def change(record: Record) -> None:
        if args.action == "add":
            if record["current_role"] != "parent":
                require_confirmation(args.parent_confirmed, f"adding a requirement while the record is with the {record['current_role']}")
            record["requirements"].append(new_requirement(record, args.spec_ref, args.verification))
            return
        item = find_item(record, "requirements", args.id)
        if light:
            attest(record, item, args.action, args.evidence_from)
        if args.action == "implemented":
            if item.get("testability"):
                item["testability_tools"] = testability_tools(root, item, args.evidence, record)
            if item.get("implemented") and any(entry.get("role") == "reviewer" for entry in latest_checks(record)):
                bump_generation(record, f"{item['id']} re-implemented")
            item.update(implemented=True, implementation_evidence=args.evidence, implemented_at=now(),
                        implemented_generation=generation(record), tested=False, test_evidence="")
            item.pop("tested_generation", None)
            if args.location:
                item["implementation"] = args.location
        elif not item["implemented"]:
            raise TrackerError("cannot test a requirement before it is implemented")
        else:
            item.update(tested=True, test_evidence=args.evidence, tested_at=now(), tested_generation=generation(record))

    roles = set(ROLES) if light else parent_roles(args.parent_confirmed) if args.action == "add" else REQUIREMENT_ROLES[args.action]
    return edit(root, args.feature, roles, change)


AMENDED_VERIFICATION = {
    "replaces": "Replaced by {source}: the replacement holds and the original no longer applies where replaced.",
    "amends": "Amended by {source}: re-verify it holds as amended.",
    "removes": "Removed by {source}: the removed behavior is gone.",
}


def spec_files(root: Path) -> dict[int, Path]:
    found: dict[int, Path] = {}
    for path in sorted((root / "specs").glob("*.md")):
        number = spec_requirements.spec_number(path)
        if number is not None:
            found.setdefault(number, path)
    return found


def import_candidates(root: Path, record: Record, include_amended: bool) -> tuple[list[tuple[str, str]], dict[str, str], list[str]]:
    """(spec_ref, verification text) per requirement, the citing requirement of each amended target, and warnings."""
    path = root / record["specification"]["path"]
    number = spec_requirements.spec_number(path)
    if number is None:
        raise TrackerError(f"cannot derive the spec number from {path.name}")
    parsed = spec_requirements.parse(path.read_text(encoding="utf-8"))
    warnings = [f"{number}:R{item.id} has no text; skipped" for item in parsed if not item.text]
    seen: set[str] = set()
    for item in parsed:
        if item.id in seen:
            warnings.append(f"duplicate requirement ID {number}:R{item.id}")
        seen.add(item.id)
    candidates = [(f"{number}:R{item.id}", item.text) for item in parsed if item.text]
    sources: dict[str, str] = {}
    if not include_amended:
        return candidates, sources, warnings
    files = spec_files(root)
    texts: dict[int, dict[str, str]] = {}
    for item in parsed:
        for reference in spec_requirements.references(item):
            if reference.spec not in texts:
                target = files.get(reference.spec)
                texts[reference.spec] = (
                    {entry.id: entry.text for entry in spec_requirements.parse(target.read_text(encoding="utf-8"))} if target else {}
                )
            original = texts[reference.spec].get(reference.requirement)
            if original is None:
                warnings.append(f"{number}:R{item.id} references {reference.ref}, which was not found; skipped")
                continue
            verification = AMENDED_VERIFICATION[reference.verb].format(source=f"{number}:R{item.id}")
            candidates.append((reference.ref, f"{verification} Original: {original}"))
            sources.setdefault(reference.ref, f"{number}:R{item.id}")
    return candidates, sources, warnings


def reconcile(root: Path, record: Record, include_amended: bool, sync: str | None = None) -> Record:
    """Bring the record's imported requirements in line with the spec. On spec-sync (`sync` = reason), requirements whose
    text changed (or whose citing requirement changed) lose their marks; unchanged ones keep marks and evidence (#44)."""
    result: Record = {"added": [], "updated": [], "changed": [], "retired": [], "skipped": [], "warnings": []}
    candidates, sources, warnings = import_candidates(root, record, include_amended)
    result["warnings"].extend(warnings)
    candidate_map = dict(candidates)
    existing = {item["spec_ref"]: item for item in record["requirements"]}
    current_spec = spec_requirements.spec_number(root / record["specification"]["path"])
    if current_spec is None:
        raise TrackerError("cannot reconcile requirements without a numbered specification")
    if record.get("import_pending") or sync:
        kept = []
        for item in record["requirements"]:
            structured = re.match(r"^([0-9]+):R", item["spec_ref"])
            imported = item.get("origin") == "imported" or (item.get("origin") is None and structured is not None)
            belongs = item.get("origin_spec") == current_spec or (structured is not None and int(structured.group(1)) == current_spec)
            in_scope = imported and (belongs or include_amended)
            if in_scope and item["spec_ref"] not in candidate_map:
                item.update(retired_at=now(), retired_generation=generation(record), retirement_reason="removed from effective specification")
                record.setdefault("retired_requirements", []).append(item)
                result["retired"].append(item["id"] + " " + item["spec_ref"])
            else:
                kept.append(item)
        record["requirements"] = kept
        existing = {item["spec_ref"]: item for item in kept}
    spec_text = (root / record["specification"]["path"]).read_text(encoding="utf-8")
    testable = {f"{current_spec}:R{rid}" for rid in spec_requirements.testability_ids(spec_text)}
    changed_refs = {ref for ref, text in candidates if ref in existing and existing[ref]["verification"] != text}
    for spec_ref, verification in candidates:
        if spec_ref in existing:
            existing[spec_ref]["testability"] = spec_ref in testable
            item = existing[spec_ref]
            if item["verification"] != verification:
                item["verification"] = verification
                result["updated"].append(item["id"] + " " + spec_ref)
            if sync and (spec_ref in changed_refs or sources.get(spec_ref) in changed_refs):
                invalidate_item(item, f"specification changed: {sync}", invalidate_implementation=True)
                result["changed"].append(item["id"] + " " + spec_ref)
            item.update(origin="imported", origin_spec=current_spec)
            result["skipped"].append(spec_ref)
            continue
        item = new_requirement(record, spec_ref, verification, "imported", current_spec)
        item["testability"] = spec_ref in testable
        record["requirements"].append(item)
        existing[spec_ref] = item
        result["added"].append(f"{item['id']} {spec_ref}")
    record.pop("import_pending", None)
    return result


def import_requirements(root: Path, args: argparse.Namespace) -> Record:
    found: Record = {}

    def change(record: Record) -> None:
        if not spec_matches(root, record):
            raise TrackerError("specification hash changed; run spec-sync before importing")
        if record["current_role"] != "parent":
            require_confirmation(args.parent_confirmed, f"importing requirements while the record is with the {record['current_role']}")
        # Amended targets are imported by default (#62), so a later spec-sync never pulls them in mid-run.
        if args.exclude_amended:
            record["exclude_amended"] = True
        else:
            record.pop("exclude_amended", None)
        found.update(reconcile(root, record, not args.exclude_amended))
        found.pop("changed")

    result = edit(root, args.feature, parent_roles(args.parent_confirmed), change)
    return {**result, **found}


def changed_file(root: Path, args: argparse.Namespace) -> Record:
    def change(record: Record) -> None:
        if args.path not in record["changed_files"]:
            record["changed_files"].append(args.path)

    return edit(root, args.feature, {"implementer", "fixer", "toolsmith"}, change)


def verifying(record: Record) -> bool:
    """Parallel verify: the reviewer (current role) and the tester (side role) work on the same patch at once."""
    return bool(record.get("verify")) and record.get("side_role") == "tester"


def acting_role(record: Record, args: argparse.Namespace) -> str:
    """The role a command acts as: the record's role, or during parallel verify the one named by --as."""
    chosen = getattr(args, "as_role", None)
    if verifying(record):
        if chosen is None:
            raise TrackerError(f"{record['feature']} is in parallel verify (the reviewer and the tester work at once): pass --as reviewer or --as tester")
        return chosen
    if chosen and chosen != record["current_role"]:
        raise TrackerError(f"--as {chosen}: the record is with the {record['current_role']}")
    return record["current_role"]


def stamp(root: Path, record: Record, role: str) -> Record:
    """A reviewer's or tester's verdict records the patch it covers (worktree mode); the acceptance gate compares it."""
    if role not in {"reviewer", "tester", "fixer"}:
        return {}
    patch = ci.code_patch(root, record)
    return {"patch": patch} if patch is not None else {}


def check(root: Path, args: argparse.Namespace) -> Record:
    superseded: Record = {}

    def add(record: Record) -> None:
        if args.name in ci.names(workspace_config(root, required=False)):
            raise TrackerError(f"{args.name} is recorded only by a CI run: `tracker pr open {record['feature']} ...` or `tracker ci run {record['feature']}`")
        latest = {item["name"]: item for item in latest_checks(record)}.get(args.name)
        role = acting_role(record, args)
        owner = next((item.get("role") for item in reversed(record["checks"])
                      if item["name"] == args.name and item.get("role") in {"reviewer", "tester"}), None)
        last = next((item for item in reversed(record["checks"]) if item["name"] == args.name), None)
        if owner is not None and role != owner and not (last is not None and last["result"] == "not_run"):
            # A not_run is no verdict: whoever runs the check may record it. Only a verifier's pass or fail stays theirs.
            raise TrackerError(f"the {owner}'s check {args.name} may only be re-recorded by the {owner}; route it back: "
                               f"`tracker handoff {record['feature']} --to {owner} --completed \"...\" --remaining \"re-record {args.name}\"`")
        if record["current_role"] == "parent":
            require_confirmation(args.parent_confirmed, "recording a check as the parent")
            if latest is not None and latest.get("role") in {"reviewer", "tester"}:
                raise TrackerError(f"the parent cannot re-record the {latest['role']}'s check {args.name}; "
                                   f"route it back: `tracker handoff {record['feature']} --to {latest['role']} ...`")
        if latest is not None:
            # Same name supersedes: gates read only the latest result per name.
            superseded.update(superseded={"name": args.name, "result": latest["result"], "role": latest.get("role", "")})
        record["checks"].append({
            "name": args.name, "method": args.method, "result": args.result,
            "evidence": args.evidence, "role": role, "generation": generation(record), "at": now(), **stamp(root, record, role),
        })

    def waive(record: Record) -> None:
        require_confirmation(args.parent_confirmed, "waiving a check")
        latest = {item["name"]: item for item in latest_checks(record)}.get(args.name)
        if latest is None or latest["result"] != "not_run":
            raise TrackerError(f"only a check whose latest result is not_run can be waived: {args.name}")
        record["checks"].append({
            "name": args.name, "method": latest["method"], "result": "waived",
            "evidence": f"Waived: {args.reason}", "user_decision": args.user_decision, "role": "parent",
            "generation": generation(record), "at": now(),
        })

    if args.action == "waive":
        return edit(root, args.feature, {"parent"}, waive)
    return {**edit(root, args.feature, set(ROLES), add), **superseded}


def bug(root: Path, args: argparse.Namespace) -> Record:
    def add(record: Record) -> None:
        finder = args.found_by or acting_role(record, args)
        status, extra = "open", {}
        if args.preexisting:
            status, extra = "follow_up", {"follow_up": "preexisting: main already has it and this change neither copies nor newly reaches it",
                                          "proof": "preexisting"}
        elif args.unproven:
            # Only a finding a run proves blocks; a high or critical one stays open for the parent to weigh.
            extra = {"proof": "unproven"}
            if args.severity in ("low", "medium"):
                status, extra["follow_up"] = "follow_up", "unproven: found by reading, no reproduction was run"
        elif args.ran:
            extra = {"proof": "ran"}
        elif not args.parent_confirmed:
            raise TrackerError("say how the finding is proven: --ran (you ran --reproduction against the real code and --actual is its "
                               "output), --unproven (found by reading; filed as a follow-up unless high or critical), or --preexisting "
                               "(main already has it)")
        record["bugs"].append({
            "id": next_id(record["bugs"], f"BUG-{record['feature']}-"), "title": args.title,
            "status": status, "severity": args.severity, "found_by": finder,
            **{name: getattr(args, name) for name in BUG_FIELDS},
            "assigned_fixer": "", "fix": "", "regression": "", "retest": "", **extra,
        })

    def transition(record: Record) -> None:
        item = find_item(record, "bugs", args.id)
        allowed = BUG_TRANSITIONS[args.action][1]
        if item["status"] not in allowed:
            raise TrackerError(f"cannot {args.action} bug in status {item['status']}")
        if args.action == "assign":
            item.update(status="assigned", assigned_fixer=args.fixer)
        elif args.action == "fixed":
            item.update(status="fixed", fix=args.fix, regression=args.regression)
            item.pop("restore", None)
        elif args.action == "verify":
            item.update(status="verified", retest=args.retest)
        elif args.action == "reopen":
            item.update(status="open", evidence=f"{item['evidence']} | Reopened: {args.evidence}", fix="", regression="", retest="")
        elif args.action == "follow-up":
            require_confirmation(args.parent_confirmed, "moving a bug to follow-up")
            if item["severity"] in ("critical", "high"):
                raise TrackerError(f"{item['id']} is {item['severity']}: it must be fixed (or closed with a user decision), not deferred")
            if item["severity"] == "medium" and not args.user_decision:
                raise TrackerError(f"{item['id']} is medium: a follow-up needs the user's decision (--user-decision \"<the user's words>\")")
            item.update(status="follow_up", follow_up=args.reason, **({"user_decision": args.user_decision} if args.user_decision else {}))
        else:
            require_confirmation(args.parent_confirmed, "closing a bug as not a bug")
            item.update(status="closed_not_a_bug", retest=args.reason, user_decision=args.user_decision)
            if item.get("restore"):
                result["restored"] = restore_flake(root, record, item)
        if args.action in ("follow-up", "close") and record["current_role"] == "parent" and record["status"] == "bugs_found":
            record["status"] = parent_status(root, record)

    result: Record = {}

    if args.action == "add":
        if args.parent_confirmed:
            if not args.found_by:
                raise TrackerError("a parent-filed bug names its finder: --found-by final-review (or the review or agent that found it)")
            return edit(root, args.feature, set(ROLES), add)
        if args.found_by:
            raise TrackerError("--found-by goes with --parent-confirmed; a reviewer or tester is recorded as the finder automatically")
        return edit(root, args.feature, {"reviewer", "tester"}, add)
    return {**edit(root, args.feature, {BUG_TRANSITIONS[args.action][0]}, transition), **result}


def restore_flake(root: Path, record: Record, item: Record) -> str:
    """A merge-queue CI failure closed as not a bug (a flake): while nobody touched the branch since, the record goes back
    to the generation, marks, and parent that passed review and test, so the merge queue can run it again."""
    snapshot = item.pop("restore")
    tree, config = record["worktree"], workspace_config(root)
    feature = record["feature"]
    if any(int(check.get("generation", 1)) > snapshot["generation"] for check in record["checks"]):
        return "no: checks were recorded after the merge queue returned it; it goes through review and test again"
    if ci.heads(root, config, tree["repos"], tree["branch"]) != snapshot["branch_shas"]:
        return f"no: {tree['branch']} changed after the merge queue returned it; it goes through review and test again"
    if generation(record) != snapshot["generation"]:
        record.setdefault("generation_history", []).append(
            {"from": generation(record), "to": snapshot["generation"], "reason": f"{item['id']} closed as not a bug: restored", "at": now()})
    record.update(generation=snapshot["generation"], requirements=snapshot["requirements"], current_role="parent")
    record.pop("fix_round", None)
    for lane in record.get("assignments", []):
        if lane["status"] == "active":
            lane.update(status="released", released_at=now(), released_by="restore")
    record["status"] = parent_status(root, record)
    record["handoff"] = {"from": "parent", "completed": f"{item['id']} closed as not a bug", "remaining": "re-run fast CI, then merge",
                         "checks_not_run": "", "next_role": "parent"}
    return (f"yes: generation {snapshot['generation']} restored with its review and test; run `tracker ci run {feature} --parent-confirmed`, "
            f"then `tracker queue add merge {feature} --parent-confirmed`")


def blocker(root: Path, args: argparse.Namespace) -> Record:
    def add(record: Record) -> None:
        record["blockers"].append({
            "id": next_id(record["blockers"], f"BLOCKER-{record['feature']}-", "BLOCKER-"), "summary": args.summary,
            "report": args.report, "status": "open", "resolution": "",
        })

    def resolve(record: Record) -> None:
        require_confirmation(args.parent_confirmed, "resolving a specification blocker")
        item = find_item(record, "blockers", args.id)
        if item.get("status", "open") != "open":
            raise TrackerError(f"blocker is already resolved: {args.id}")
        item.update(status="resolved", resolution=args.resolution, resolved_during_role=record["current_role"])

    if args.action == "add":
        return edit(root, args.feature, {"implementer", "reviewer", "tester", "fixer", "toolsmith"}, add)
    return edit(root, args.feature, set(ROLES), resolve)


def gap_target(args: argparse.Namespace) -> tuple[str, str]:
    if args.second:
        return args.first, args.second
    match = re.fullmatch(r"GAP-(.+)-([0-9]{3,})", args.first)
    if not match:
        raise TrackerError("pass <feature> <gap-id>, or a fully qualified GAP-<feature>-NNN")
    return match.group(1), args.first


def tool_gap(root: Path, args: argparse.Namespace) -> Any:
    if args.action == "list":
        records = [load(root, args.feature)] if args.feature else load_all(root)
        return [
            {"feature": record["feature"], **item} for record in records for item in record.get("tool_gaps", [])
            if not args.open or item["status"] == "open"
        ]
    if args.action == "add":
        wanted = toolkit.capability(args.capability)

        def add(record: Record) -> None:
            known = {item["id"] for item in record["requirements"]}
            unknown = sorted(set(args.requirement) - known)
            if unknown:
                raise TrackerError(f"unknown requirement ID: {', '.join(unknown)}")
            gaps = record.setdefault("tool_gaps", [])
            gaps.append({
                "id": next_id(gaps, f"GAP-{record['feature']}-"), "capability": wanted, "requirements": sorted(set(args.requirement)),
                "why": args.why, "status": "open", "found_by": "parent" if args.parent_confirmed else record["current_role"],
                "added_at": now(), "tool": "", "resolution": "",
                **({"recorded_during_role": record["current_role"]} if args.parent_confirmed else {}),
            })

        return edit(root, args.feature, set(ROLES) if args.parent_confirmed else {"reviewer", "tester"}, add)
    feature, gap_id = gap_target(args)

    def resolve(record: Record) -> None:
        item = find_item(record, "tool_gaps", gap_id)
        if item["status"] != "open":
            raise TrackerError(f"tool gap is already {item['status']}: {gap_id}")
        tool = toolkit.find(toolkit.effective(root, record), args.tool)
        if not toolkit.provides(tool, item["capability"]):
            raise TrackerError(f"{args.tool} does not provide {item['capability']}; add the capability with toolkit update")
        if toolkit.stale(tool):
            raise TrackerError(f"{args.tool} has no passing smoke run since its last change; run toolkit verify {args.tool}")
        item.update(status="resolved", tool=args.tool, resolution=args.evidence, resolved_at=now())

    def defer(record: Record) -> None:
        require_confirmation(args.parent_confirmed, "deferring a tool gap")
        item = find_item(record, "tool_gaps", gap_id)
        if item["status"] != "open":
            raise TrackerError(f"tool gap is already {item['status']}: {gap_id}")
        item.update(status="deferred", resolution=f"Deferred: {args.reason}", user_decision=args.user_decision,
                    resolved_at=now(), resolved_during_role=record["current_role"])
        if record["current_role"] == "parent":
            record["status"] = parent_status(root, record)

    if args.action == "resolve":
        return edit(root, feature, {"toolsmith"}, resolve)
    return edit(root, feature, set(ROLES), defer)


def toolkit_command(root: Path, args: argparse.Namespace) -> Any:
    feature = getattr(args, "feature", None)
    if args.action == "list":
        return toolkit.listing(root, toolkit.capability(args.capability) if args.capability else None, load(root, feature) if feature else None)
    if args.action == "summary":
        return toolkit.summary(root, None, load(root, feature) if feature else None)
    if args.action in ("add", "update", "remove"):
        if not feature:
            return {"add": toolkit.add, "update": toolkit.update}[args.action](root, args, now()) if args.action != "remove" else toolkit.remove(root, args)
        found: list[Any] = []
        change = {"add": lambda record: found.append(toolkit.add(root, args, now(), record)),
                  "update": lambda record: found.append(toolkit.update(root, args, now(), record)),
                  "remove": lambda record: found.append(toolkit.remove(root, args, record))}[args.action]
        edit(root, feature, set(ROLES), change)
        return {**found[0], "feature": feature, "shared_at": "archive"}
    tree = load(root, feature).get("worktree") if feature else None
    if feature and not tree:
        raise TrackerError(f"{feature} has no worktree; drop --feature to verify on main")
    if feature:
        found = []
        edit(root, feature, set(ROLES), lambda record: found.append(
            toolkit.verify(root, args.names, args.timeout, now(), tree["branch"], record)))
        result = found[0]
    else:
        result = toolkit.verify(root, args.names, args.timeout, now(), None)
    if result["failed"]:
        tails = "; ".join(f"{item['name']}: {item.get('output_tail', '')}" for item in result["results"] if not item["passed"])
        raise TrackerError(f"toolkit smoke failed: {tails}")
    return result


READ_ONLY_ROLES = ("planner", "tester")  # handoff creates their read-only assignment when none is active


def auto_assign(record: Record, role: str) -> None:
    """A read-only lane for the planner or tester, so their brief always has an active assignment."""
    items = record.setdefault("assignments", [])
    if any(item["status"] == "active" and item["role"] == role for item in items):
        return
    for item in items:
        if item["status"] == "active":
            item.update(status="released", released_at=now())
    items.append({"id": next_id(items, f"ASSIGN-{record['feature']}-"), "role": role, "paths": [], "status": "active",
                  "at": now(), "auto": True})


def plan_guard(record: Record, args: argparse.Namespace) -> None:
    """The implementer (executor) starts from a plan once a spec is more than trivial."""
    if plans.latest(record) or not plans.needs_plan(record):
        return
    if args.parent_confirmed and args.reason:
        record["plan_waiver"] = {"reason": args.reason, "at": now()}
        return
    if record.get("plan_waiver"):
        return
    size = f"{len(record['requirements'])} requirements, areas: {', '.join(sorted(plans.areas(record))) or 'unknown'}"
    raise TrackerError(f"a plan is required before implementation ({size}): `tracker handoff {record['feature']} --to planner "
                       f'--completed "..." --remaining "plan it"`, then `tracker plan add`; or skip it with '
                       f'`--parent-confirmed --reason "..."`')


def ask(record: Record, args: argparse.Namespace) -> None:
    source = record["current_role"]
    if args.to != "parent" or source == "parent":
        raise TrackerError("--question goes from a subagent role to the parent: `handoff <feature> --to parent --question \"...\"`")
    questions = record.setdefault("questions", [])
    questions.append({"id": next_id(questions, f"Q-{record['feature']}-"), "role": source, "text": args.question,
                      "status": "open", "resume_status": record["status"], "at": now(), "answer": ""})
    record["current_role"] = "parent"
    record["status"] = "needs_answer"
    record["handoff"] = {"from": source, "completed": args.completed or "", "remaining": args.remaining or f"Question: {args.question}",
                         "checks_not_run": args.checks_not_run, "next_role": "parent"}


def handoff(root: Path, args: argparse.Namespace) -> Record:
    if not args.question and not (args.completed and args.remaining):
        raise TrackerError("handoff needs --completed and --remaining (or --to parent --question \"...\")")
    config = workspace_config(root, required=False)

    def change(record: Record) -> None:
        if verifying(record) and not args.question:
            finish_verify(record, args)
            return
        if getattr(args, "as_role", None) and args.as_role != record["current_role"]:
            raise TrackerError(f"--as {args.as_role}: the record is with the {record['current_role']}")
        source, target = record["current_role"], args.to
        first_look = source == target == "parent" and record["status"] == "new"  # old flow: init, then handoff --to parent
        replan = (source, target) == ("implementer", "planner") and args.parent_confirmed and not any(item["implemented"] for item in record["requirements"])
        light = getattr(args, "light", None)
        if light and (source, target) != ("fixer", "tester"):
            raise TrackerError("--light sends a fixer's round straight to the tester: `handoff --to tester --light \"...\"` as the fixer")
        if target not in HANDOFFS[source] and not first_look and not replan and not light:
            raise TrackerError(f"{source} cannot hand off to {target}; allowed: {', '.join(sorted(HANDOFFS[source]))}")
        if args.question:
            ask(record, args)
            return
        if record.get("side_role") and target != "parent":
            raise TrackerError(f"the {record['side_role']} still works alongside the {source}; it runs "
                               f"`tracker join {record['feature']} --completed \"...\"` first (joined before review and retest)")
        if source == "planner" and not plans.latest(record):
            raise TrackerError(f"no plan stored; run `tracker plan add {record['feature']} --from - <<'PLAN' ... PLAN` first")
        if ((target == "reviewer" or light) and source in {"implementer", "fixer"} and record.get("worktree") and config and config["ci"]
                and not getattr(args, "via_pr", False)):
            raise TrackerError(f"worktree mode with ci: a writer opens a PR instead (conflict check and fast CI, then the reviewer): "
                               f"`tracker pr open {record['feature']} --completed \"...\" --remaining \"...\"{' --light \"...\"' if light else ''}`")
        if light:
            errors, measured = fixround.light_errors(root, config, record)
            if errors:
                raise TrackerError("this fix needs a fresh review (hand off to the reviewer): " + "; ".join(errors))
            record["checks"].append({
                "name": "rereview-skipped", "method": "tracker handoff --light", "result": "passed", "role": "fixer",
                "evidence": f"{light}. Fix diff: {measured['lines']} lines in {', '.join(measured['files']) or 'no files'}; "
                            f"low bugs {', '.join(measured['bugs'])}", "generation": generation(record), "at": now(), "light": measured,
                **stamp(root, record, "fixer"),
            })
        review_skipped = source == "implementer" and target == "tester"
        if review_skipped:
            skip_errors = review_skip_errors(record)
            if skip_errors:
                raise TrackerError("implementer cannot hand off to tester: " + "; ".join(skip_errors) + "; hand off to reviewer")
        gaps = [item["id"] for item in open_tool_gaps(record)]
        if target == "tester" and gaps:
            raise TrackerError(f"open tool gaps: {', '.join(gaps)}; hand off to parent to dispatch the toolsmith")
        if target == "tester" and not review_skipped and not review_passes(latest_checks(record)):
            raise TrackerError("tester handoff requires a passing reviewer check in the current implementation generation")
        if target in {"reviewer", "tester"}:
            if source in {"fixer", "reviewer"} and any(item["status"] in {"open", "assigned"} for item in record["bugs"]):
                raise TrackerError(f"{source} cannot hand off to {target} while bugs are open or assigned; hand off to parent")
            # A role re-records its own failed checks after receiving the record (#17, #39).
            errors = gate_errors(root, record, "ready-test", exempt_roles=("tester", target))
            if errors:
                raise TrackerError("handoff blocked: " + "; ".join(errors))
            if target == "reviewer":
                record["status"] = "ready_for_review"
                if parallel_verify(config, record, source):
                    record.update(status="ready_for_verify", verify={"at": now(), "from": source}, side_role="tester")
            else:
                retest = any(item["status"] == "fixed" for item in record["bugs"])
                record["status"] = "ready_for_retest" if retest else "ready_for_test"
        elif target == "fixer":
            if not any(item["status"] == "assigned" for item in record["bugs"]):
                raise TrackerError("no assigned bugs for fixer")
            if generation_has_work(record):
                bump_generation(record, "fixer started a code revision")
            fixround.start(root, config, record)
            record["status"] = "fixing"
        elif target == "implementer":
            start_guard(root, record, args.parent_confirmed, args.user_decision, "handoff")
            plan_guard(record, args)
            record["status"] = "implementing"
        elif target == "planner":
            record["status"] = "planning"
        elif target == "toolsmith":
            if not gaps:
                raise TrackerError("no open tool gaps for toolsmith")
            record["status"] = "tooling"
        writers = [item["id"] for item in record.get("assignments", []) if item["status"] == "active" and item["role"] == "implementer"]
        if source == "implementer" and len(writers) > 1:
            # A handoff would release every executor lane, including running siblings' (#78).
            raise TrackerError(f"parallel executors still hold lanes ({', '.join(writers)}). An executor ending its batch runs "
                               f"`tracker join {record['feature']} --assignment <its ID> --completed \"...\"`; the last one hands off. "
                               f"Parent: release a lane with `tracker assign {record['feature']} --release --assignment <ID> --parent-confirmed`.")
        tree = record.get("worktree")
        if tree and source != target and source in {"implementer", "fixer", "toolsmith"}:
            # The branch holds every round, so reviewers diff it against main and the merge has one source.
            try:
                for repo in tree["repos"]:
                    workspace.checkpoint(root, repo, tree["branch"], f"{record['feature']} {source} {generation(record)}")
            except workspace.WorkspaceError as error:
                raise TrackerError(str(error)) from error
        if source != target and source in {"implementer", "fixer", "toolsmith"}:
            # A finished writer frees its lane so parallel specs can claim those paths (#51).
            for item in record.get("assignments", []):
                if item["status"] == "active" and item["role"] == source:
                    item.update(status="released", released_at=now(), released_by="handoff")
        if target in READ_ONLY_ROLES:
            auto_assign(record, target)
        if record.get("side_role") == "tester" and record.get("verify"):
            add_lane(record, "tester")
        elif record.get("verify") and target == "parent":
            record.pop("verify")
        record["current_role"] = target
        if target == "parent":
            record["status"] = parent_status(root, record)
        record["handoff"] = {
            "from": source, "completed": args.completed, "remaining": args.remaining,
            "checks_not_run": args.checks_not_run, "next_role": target,
        }
        if review_skipped:
            record["handoff"]["review_skipped"] = True

    return edit(root, args.feature, set(ROLES), change)


def parallel_verify(config: Record | None, record: Record, source: str) -> bool:
    """A writer's handoff to review starts review and test at once on the same patch (workspace.json `verify`, default
    parallel in worktree mode); open tool gaps keep the tester out, so review then runs alone."""
    return bool(config and record.get("worktree") and config.get("verify") == "parallel" and source in {"implementer", "fixer"}
                and not open_tool_gaps(record))


def add_lane(record: Record, role: str) -> None:
    """A read-only lane for a parallel role, keeping the other role's lane."""
    items = record.setdefault("assignments", [])
    if not any(item["status"] == "active" and item["role"] == role for item in items):
        items.append({"id": next_id(items, f"ASSIGN-{record['feature']}-"), "role": role, "paths": [], "status": "active", "at": now(), "auto": True})


def finish_verify(record: Record, args: argparse.Namespace) -> None:
    """One of the two parallel roles is done: it hands off to the parent, and the other keeps the record. The last
    one's ordinary `handoff --to parent` returns the record."""
    role = acting_role(record, args)
    if args.to != "parent":
        raise TrackerError(f"during parallel verify each role ends with `tracker handoff {record['feature']} --to parent --as {role} "
                           "--completed \"...\" --remaining \"...\"`; the last one returns the record to the parent")
    if not (args.completed and args.remaining):
        raise TrackerError("handoff needs --completed and --remaining")
    other = "tester" if role == "reviewer" else "reviewer"
    for item in record.get("assignments", []):
        if item["status"] == "active" and item["role"] == role:
            item.update(status="released", released_at=now(), released_by="verify")
    record.setdefault("side_handoffs", []).append({"role": role, "completed": args.completed, "remaining": args.remaining,
                                                   "checks_not_run": args.checks_not_run, "at": now()})
    record.pop("side_role")
    record["current_role"] = other
    retest = any(item["status"] == "fixed" for item in record["bugs"])
    record["status"] = "ready_for_review" if other == "reviewer" else ("ready_for_retest" if retest else "ready_for_test")
    record["handoff"] = {"from": role, "completed": args.completed, "remaining": args.remaining, "checks_not_run": args.checks_not_run,
                         "next_role": other, "verify": "the other role finishes, then hands off to the parent"}


def answer(root: Path, args: argparse.Namespace) -> Record:
    def change(record: Record) -> None:
        pending = open_questions(record)
        if not pending:
            raise TrackerError("no open question; to replan without one, `tracker handoff <feature> --to planner ...`")
        item = pending[-1]
        target = "planner" if args.replan else item["role"]
        item.update(status="answered", answer=args.text, replan=args.replan, answered_at=now())
        record["current_role"] = target
        record["status"] = "planning" if args.replan else item.get("resume_status") or "implementing"
        if target in READ_ONLY_ROLES:
            auto_assign(record, target)
        record["handoff"] = {"from": "parent", "completed": f"Answered {item['id']}", "remaining": args.text,
                             "checks_not_run": record["handoff"].get("checks_not_run", ""), "next_role": target}

    return edit(root, args.feature, {"parent"}, change)


def read_source(source: str) -> str:
    if source == "-":
        return sys.stdin.read()
    try:
        return Path(source).read_text(encoding="utf-8")
    except OSError as error:
        raise TrackerError(f"cannot read plan file: {error}") from error


def plan_command(root: Path, args: argparse.Namespace) -> Any:
    if args.action == "show":
        record = load(root, args.feature)
        stored = record.get("plans") or []
        if not stored:
            raise TrackerError(f"no plan stored for {record['feature']}")
        chosen = stored[-1] if args.version is None else next((item for item in stored if item["version"] == args.version), None)
        if chosen is None:
            raise TrackerError(f"no plan version {args.version}; versions: {', '.join(str(item['version']) for item in stored)}")
        return plans.brief_text(chosen, args.batch, f"tracker plan show {record['feature']}") + "\n"
    text = read_source(args.source)
    config = workspace_config(root, required=False)
    result: Record = {}

    def change(record: Record) -> None:
        if record["current_role"] not in {"planner", "parent"}:
            require_confirmation(args.parent_confirmed, f"storing a plan while the record is with the {record['current_role']}")
        parsed, warnings = plans.parse(text, [item["id"] for item in record["requirements"]])
        if config:
            added = plans.registry_paths(config["registries"], parsed["ownership"])
            parsed["ownership"] += added
            result.update(registries=added) if added else None
        stored = record.setdefault("plans", [])
        version = len(stored) + 1
        stored.append({"version": version, "generation": generation(record), "added_by": record["current_role"], "at": now(), **parsed})
        result.update(plan_version=version, batches=[f"{item['number']}: {', '.join(item['requirements'])}" for item in parsed["batches"]],
                      ownership=parsed["ownership"], warnings=warnings)

    return {**edit(root, args.feature, set(ROLES), change), **result}


def gate(root: Path, args: argparse.Namespace) -> Record:
    name = args.gate
    record = load(root, args.feature)
    errors = gate_errors(root, record, name)
    if errors:
        raise TrackerError(f"{name} gate failed: " + "; ".join(errors))
    result: Record = {"feature": record["feature"], "gate": name, "passed": True}
    attested = parent_attested(record)
    if attested:
        result["parent_attested"] = attested
    not_applicable = [item["name"] for item in latest_checks(record) if item["result"] == "not_applicable"]
    if not_applicable:
        result["checks_not_applicable"] = not_applicable
    return result


def planned_globs(record: Record) -> list[str]:
    """Ownership of the record's latest plan (any generation) plus the paths of its active assignments."""
    stored = record.get("plans") or []
    globs = list((plans.latest(record) or (stored[-1] if stored else {})).get("ownership") or [])
    globs += [glob for item in record.get("assignments", []) if item["status"] == "active" for glob in item.get("paths") or []]
    return list(dict.fromkeys(globs))


def overlap_plans(root: Path) -> list[Record]:
    """Pairs of active records whose planned or assigned globs may select the same files (approximate: literal prefixes)."""
    records = [(record["feature"], planned_globs(record)) for record in load_all(root)]
    shared = []
    for index, (feature, globs) in enumerate(records):
        for other, other_globs in records[index + 1:]:
            pairs = list(dict.fromkeys(f"{left} <-> {right}" for left, right in lanes.overlap(globs, other_globs)))
            if pairs:
                shared.append({"features": [feature, other], "globs": pairs})
    return shared


def overlap(root: Path, args: argparse.Namespace) -> list[Record]:
    if args.plans:
        return overlap_plans(root)
    def area(path: str) -> str:
        parts = Path(path).parts
        return "/".join(parts[: args.depth] if args.depth > 0 else parts)

    records = [(record["feature"], {area(path) for path in record["changed_files"]}) for record in load_all(root)]
    shared = []
    for index, (feature, areas) in enumerate(records):
        for other, other_areas in records[index + 1:]:
            common = sorted(areas & other_areas)
            if common:
                shared.append({"features": [feature, other], "paths": common})
    return shared


def spec_check(root: Path, args: argparse.Namespace) -> Record:
    record = load(root, args.feature)
    if not spec_matches(root, record):
        raise TrackerError("specification hash changed")
    return {"feature": record["feature"], "specification_unchanged": True}


def imported_requirements(record: Record) -> bool:
    return any(item.get("origin") == "imported" for item in record["requirements"])


def spec_sync(root: Path, args: argparse.Namespace) -> Record:
    found: Record = {}

    def change(record: Record) -> None:
        require_confirmation(args.parent_confirmed, "spec-sync")
        specification = record["specification"]
        current = digest(root / specification["path"])
        if current == specification["sha256"]:
            raise TrackerError("specification is unchanged; nothing to sync")
        entry = {"previous_sha256": specification["sha256"], "sha256": current, "reason": args.reason, "at": now()}
        specification.setdefault("history", []).append(entry)
        specification["sha256"] = current
        if not imported_requirements(record) or record.get("import_pending"):
            # Hand-added requirements can't be diffed against the spec: invalidate everything, then `requirement import`.
            record["import_pending"] = True
            bump_generation(record, f"specification changed: {args.reason}", invalidate_implementation=True)
            return
        found.update(reconcile(root, record, not record.get("exclude_amended"), sync=args.reason))
        entry.update(changed=found["changed"], added=found["added"], retired=found["retired"])
        touched = [line.split(" ", 1)[0] for line in found["changed"] + found["added"] + found["retired"]]
        plan = plans.latest(record, any_generation=True)
        if plan and touched:
            plans.mark_stale(plan, touched, args.reason, now())
        if record["current_role"] == "parent":
            record["status"] = parent_status(root, record)
        found.pop("updated")
        found.pop("skipped")

    return {**edit(root, args.feature, {"parent"}, change), **found}


def archive(root: Path, args: argparse.Namespace) -> Record:
    record = load(root, args.feature)
    require_role(record, {"parent"})
    require_confirmation(args.parent_confirmed, "archive")
    errors = gate_errors(root, record, "acceptance")
    if errors:
        raise TrackerError("archive blocked: " + "; ".join(errors))
    if record_path(root, record["feature"], archived=True).exists():
        raise TrackerError("archived implementation record already exists")
    tree, removed = record.get("worktree"), []
    config = workspace_config(root, required=False)
    if tree and config:
        try:
            unmerged = [repo for repo in tree["repos"] if not workspace.merged(root / repo / config["main"], tree["branch"])]
            if unmerged:
                raise TrackerError(f"archive blocked: {tree['branch']} is not merged in {', '.join(unmerged)}; "
                                   f"`tracker worktree merge {record['feature']} --parent-confirmed` first (in acceptance order)")
            removed = remove_worktree(root, config, tree, False, None)
        except workspace.WorkspaceError as error:
            raise TrackerError(str(error)) from error
        tree["removed_at"] = now()
    shared = toolkit.merge_changes(root, record)
    record.update(status="accepted", current_role="parent")
    if record.get("pr") and record["pr"].get("state") == "open":
        record["pr"].update(state="merged", merged_at=record["pr"].get("merged_at") or now())
    for item in record.get("assignments", []):
        if item["status"] == "active":
            item.update(status="released", released_at=now())
    touch(record)
    save(root, record, archived=True)
    remove(root, record["feature"])
    return {"feature": record["feature"], "archived": True, **({"removed_worktrees": removed} if removed else {}),
            **({"toolkit_shared": shared} if shared else {})}


def abandon(root: Path, args: argparse.Namespace) -> Record:
    """A spec split or replaced before acceptance: its record leaves the queue but keeps its history."""
    record = load(root, args.feature)
    require_confirmation(args.parent_confirmed, "abandoning a record")
    if not args.user_decision.strip():
        raise TrackerError("abandoning a record needs the user's decision (--user-decision \"<the user's words>\")")
    target = root / "implementation" / "abandoned"
    if (target / f"{record['feature']}.json").exists():
        raise TrackerError(f"implementation/abandoned/{record['feature']}.json already exists")
    for item in record.get("assignments", []):
        if item["status"] == "active":
            item.update(status="released", released_at=now(), released_by="abandon")
    record["abandoned"] = {"at": now(), "from_status": record["status"], "reason": args.reason, "user_decision": args.user_decision,
                           "superseded_by": [f"{target_id:04d}" for target_id in args.superseded_by]}
    record.update(status="abandoned", current_role="parent")
    if record.get("pr"):
        record["pr"].update(state="closed", closed_at=now())
    touch(record)
    target.mkdir(parents=True, exist_ok=True)
    write_atomic(target / f"{record['feature']}.json", json.dumps(record, indent=2, sort_keys=True) + "\n")
    write_atomic(target / f"{record['feature']}.md", markdown(record))
    remove(root, record["feature"])
    spec_id = int(record["feature"][:4]) if record["feature"][:4].isdigit() else record["feature"]
    tree = record.get("worktree")
    return {"feature": record["feature"], "abandoned": True,
            **({"worktree": f"kept: branch {tree['branch']} ({', '.join(tree['repos'])}); carry its commits into the new spec's branch, "
                            f"then `git worktree remove` it"} if tree and not tree.get("removed_at") else {}),
            "next": f"`spec defer {spec_id} --reason \"...\" --parent-confirmed` so ready/next skip it until its successor is accepted"}


def restore(root: Path, args: argparse.Namespace) -> Record:
    require_confirmation(args.parent_confirmed, "restore")
    if record_path(root, args.feature).exists():
        raise TrackerError("active implementation record already exists")
    record = load(root, args.feature, archived=True)
    if args.touches:
        # A narrow restore: a new generation (fresh review and test checks are required), but only the touched
        # requirements lose their marks; the others keep their evidence.
        known = {item["id"] for item in record["requirements"]}
        unknown = [identifier for identifier in args.touches if identifier not in known]
        if unknown:
            raise TrackerError(f"unknown requirements: {', '.join(unknown)} (see `tracker requirement list {record['feature']}` after restoring)")
        previous = generation(record)
        for item in record["requirements"]:
            if item["id"] in args.touches:
                invalidate_item(item, "accepted implementation restored for a narrow fix", True, previous + 1)
            elif item.get("implemented"):
                item["implemented_generation"] = previous + 1
        record["generation"] = previous + 1
        record.setdefault("generation_history", []).append(
            {"from": previous, "to": previous + 1, "reason": f"restored for {', '.join(args.touches)}", "at": now()})
        remaining = f"Fix and retest {', '.join(args.touches)}; review and retest the change"
    else:
        bump_generation(record, "accepted implementation restored", invalidate_implementation=True)
        remaining = "Reimplementation and independent retest"
    record.update(status="implementing", current_role="parent")
    record["handoff"] = {
        "from": "parent", "completed": "Previous acceptance reopened",
        "remaining": remaining, "checks_not_run": "", "next_role": "implementer",
    }
    touch(record)
    save(root, record)
    remove(root, record["feature"], archived=True)
    return summary(record, root)


def early_gate(root: Path, record: Record, candidates: list[Record | None], confirmed: bool, decision: str | None, during: str) -> Record | None:
    """An early record may run a batch only when the specs it requires are accepted (any candidate batch suffices).
    Returns the override to store when the parent overrides with the user's decision, else None."""
    if not record.get("early"):
        return None
    blocked = [deps.blocked_batch(record, item, root) for item in candidates]
    if any(not item for item in blocked):
        return None
    waiting = sorted({name for item in blocked for name in item})
    if confirmed and decision and decision.strip():
        return {"pending": waiting, "user_decision": decision, "during": during, "at": now()}
    raise TrackerError(f"early start: {record['feature']} still requires unaccepted specs {', '.join(waiting)} for this batch; run a batch marked "
                       f"`**Requires:** none` or one whose required specs are accepted, or (user decision only) --parent-confirmed --user-decision \"<the user's words>\"")


def plan_batches(record: Record, number: int | None, whole: bool) -> list[Record | None]:
    """The batches a lane or brief covers: the named one, else every batch (`whole`: it runs them all, a single-batch plan counts as its batch)."""
    plan = plans.latest(record)
    if plan is None:
        return [None]
    if number is not None:
        return [plans.batch(plan, number)]
    return [plan["batches"][0]] if whole and len(plan["batches"]) == 1 else [None] if whole else list(plan["batches"])


def overlap_error(root: Path, clashes: list[tuple[str, Record, str]], feature: str, role: str, tracker: str) -> TrackerError:
    """Name every overlapping pair, the narrowest non-overlapping globs that exist on disk, and a carve-out (#64)."""
    taken = sorted({glob for other in lanes.active_assignments(root) if other["feature"] != feature for glob in other.get("paths") or []})
    lines = [f"{ours} overlaps {theirs} in {other['id']} ({other['feature']}, {other['role']})" for ours, other, theirs in clashes]
    for ours in dict.fromkeys(ours for ours, _, _ in clashes):
        narrow = lanes.narrower(root, ours, taken)
        if narrow:
            lines.append(f"non-overlapping globs under {ours}: {' '.join(narrow)}")
    for ours, other, theirs in clashes:
        if lanes.covers(theirs, ours):
            lines.append(f"or take {ours} from {other['id']}: `{tracker} assign {feature} --role {role} --carve {ours} --from {other['id']} --parent-confirmed`")
    return TrackerError("paths overlap another active lane: " + "; ".join(dict.fromkeys(lines))
                        + f"; narrow --paths, or finish that spec first (`{tracker} assign <feature> --release --parent-confirmed`)")


def assign(root: Path, args: argparse.Namespace) -> Record:
    tracker = "spec-tracker"
    if not (args.paths or args.read_only or args.release or args.from_plan or args.carve):
        raise TrackerError("one of --paths, --read-only, --release, --from-plan, or --carve is required")
    if not args.release and not args.role:
        raise TrackerError(f"--role is required; e.g. `{tracker} assign {args.feature} --role implementer --paths be/internal/chat/** --parent-confirmed`")
    if bool(args.carve) != bool(args.carve_from) or (args.carve and (args.read_only or args.release)):
        raise TrackerError("--carve GLOB needs --from ASSIGNMENT (the other spec's active lane) and grants paths, so not with --read-only or --release")
    override = None
    try:
        if args.from_plan:
            # Fix rounds bump the generation; fixers and toolsmiths keep the plan's ownership.
            latest_plan = plans.latest(load(root, args.feature), any_generation=args.role in ("fixer", "toolsmith"))
            if latest_plan is None:
                raise TrackerError(f"no plan stored for {args.feature}; `{tracker} plan add {args.feature} --from <file>` first")
            globs = list(latest_plan["ownership"])
            if args.batch and args.role == "implementer":
                # #73: a batch lane holds only the batch's files, so disjoint batches can run as --parallel executors.
                globs = batch_lane(root, latest_plan, args.batch)
            if args.role == "implementer":
                record = load(root, args.feature)
                override = early_gate(root, record, plan_batches(record, args.batch, False), args.parent_confirmed, args.user_decision, "assign")
        else:
            globs = [lanes.validate(item) for item in args.paths or []]
        carves = [lanes.validate(item) for item in args.carve or []]
    except ValueError as error:
        raise TrackerError(str(error)) from error
    globs = list(dict.fromkeys(globs + carves))
    result: dict[str, Any] = {}

    config = workspace_config(root, required=False)
    if args.parallel and args.role != "implementer":
        raise TrackerError("--parallel runs several executors (implementer) of one spec; use --alongside for a toolsmith beside the fixer")
    if args.assignment and not args.release:
        raise TrackerError("--assignment ID goes with --release")
    if args.slot_class:
        queue = queues.ROLE_QUEUE.get(args.role or "")
        if queue is None or config is None or args.slot_class not in config["slots"][queue]:
            classes = ", ".join(config["slots"][queue]) if queue and config else "none (worktree mode only)"
            raise TrackerError(f"--slot-class goes with --role reviewer|tester and a class from {workspace.CONFIG} slots: {classes}")

    def change(record: Record) -> None:
        require_confirmation(args.parent_confirmed, "assigning paths")
        tree = record.get("worktree")
        if config and not args.release and args.role in {"implementer", "fixer", "toolsmith"} and globs and not tree:
            raise TrackerError(f"worktree mode: writers work in the spec's branch; `tracker worktree create {record['feature']} --parent-confirmed` first")
        if override:
            record.setdefault("dependency_overrides", []).append(override)
        items = record.setdefault("assignments", [])
        if args.release and args.assignment:
            item = next((item for item in items if item["id"] == args.assignment and item["status"] == "active"), None)
            if item is None:
                raise TrackerError(f"{args.assignment} is not an active assignment of {record['feature']}")
            item.update(status="released", released_at=now())
            return
        side = record.get("side_role")
        if args.alongside:
            alongside_guard(record, args.role)
        for item in items:
            # The side lane survives a reassignment of the main role (and vice versa with --alongside); --release ends both.
            # --parallel keeps the spec's other executor lanes (#78).
            keep = not args.release and (args.alongside or (side and item["role"] == side) or (args.parallel and item["role"] == "implementer"))
            if item["status"] == "active" and not keep:
                item.update(status="released", released_at=now())
        if args.release:
            record.pop("side_role", None)
            return
        if args.parallel:
            shared = [f"{ours} overlaps {theirs} ({item['id']})" for item in items if item["status"] == "active" and item["role"] == "implementer"
                      for ours, theirs in lanes.overlap(globs, item.get("paths") or [])]
            if shared:
                raise TrackerError("--parallel needs a lane disjoint from the spec's other executors: " + "; ".join(shared))
        others = [other for other in lanes.active_assignments(root) if other["feature"] != record["feature"]]
        if tree:
            # Specs in their own worktrees never share files; overlap only predicts merge conflicts.
            result["merge_risk"] = [f"{ours} ~ {theirs} ({other['feature']})" for other in others if other.get("branch")
                                    for ours, theirs in lanes.lane_overlap(globs, other)]
            others = [other for other in others if not other.get("branch")]
        if args.alongside:
            mine = [item for item in items if item["status"] == "active"]
            shared = [f"{ours} overlaps {theirs} ({item['id']})" for item in mine for ours, theirs in lanes.overlap(globs, item.get("paths") or [])]
            if shared:
                raise TrackerError("--alongside needs a lane disjoint from the fixer's: " + "; ".join(shared))
            record["side_role"] = args.role
        source = None
        if carves:
            source = next((other for other in others if other["id"] == args.carve_from), None)
            if source is None:
                raise TrackerError(f"--from {args.carve_from} is not another spec's active assignment")
            wide = [glob for glob in carves if not any(lanes.covers(path, glob) for path in source.get("paths") or [])]
            if wide:
                raise TrackerError(f"--carve {', '.join(wide)} is not inside {source['id']}'s lane ({', '.join(source.get('paths') or [])}); carve a narrower glob")
        clashes = [
            (ours, other, theirs) for other in others for ours, theirs in lanes.lane_overlap(globs, other)
            if not (other is source and any(lanes.covers(glob, ours) for glob in carves))
        ]
        if clashes:
            raise overlap_error(root, clashes, record["feature"], args.role, tracker)
        item = {"id": next_id(items, f"ASSIGN-{record['feature']}-"), "role": args.role, "paths": globs, "status": "active", "at": now(),
                **({"alongside": True} if args.alongside else {}), **({"branch": tree["branch"]} if tree else {}),
                **({"batch": args.batch} if args.batch else {}), **({"slot_class": args.slot_class} if args.slot_class else {})}
        if source is not None:
            item["carved_from"] = [{"glob": glob, "from": source["id"], "feature": source["feature"]} for glob in carves]
            carve(root, source, carves, item["id"], record["feature"])
        items.append(item)
        result.update(assignment=item["id"], role=args.role, paths=globs, claim=f"{tracker} claim {item['id']}")
        if source is not None:
            result["carved"] = f"{', '.join(carves)} from {source['id']} ({source['feature']}); its agent's writes there now warn"

    return {**edit(root, args.feature, set(ROLES), change), **result}


def alongside_guard(record: Record, role: str) -> None:
    """#52: the toolsmith may build tools for open gaps while the fixer fixes bugs, on a disjoint lane."""
    if role != "toolsmith" or record["current_role"] != "fixer":
        raise TrackerError("--alongside runs a toolsmith beside an active fixer: the record must be with the fixer and --role toolsmith")
    if not open_tool_gaps(record):
        raise TrackerError("no open tool gaps for a toolsmith")
    if record.get("side_role"):
        raise TrackerError(f"a {record['side_role']} already works alongside; it runs `join` first")


def join(root: Path, args: argparse.Namespace) -> Record:
    """The side toolsmith's last command: release its lane and log what it built; the fixer's handoff then proceeds.
    With --assignment, an executor ending a batch releases only its own lane (#78: parallel siblings keep working)."""
    def change(record: Record) -> None:
        if args.assignment:
            item = next((item for item in record.get("assignments", [])
                         if item["id"] == args.assignment and item["status"] == "active" and item["role"] == "implementer"), None)
            if item is None:
                raise TrackerError(f"{args.assignment} is not an active executor lane of {record['feature']}")
            item.update(status="released", released_at=now(), released_by="join")
            record.setdefault("batch_reports", []).append({"assignment": item["id"], "batch": item.get("batch"), "completed": args.completed,
                                                           "at": now()})
            return
        side = record.get("side_role")
        if not side:
            raise TrackerError("no side role is working alongside; use `handoff`")
        for item in record.get("assignments", []):
            if item["status"] == "active" and item["role"] == side:
                item.update(status="released", released_at=now(), released_by="join")
        record.setdefault("side_handoffs", []).append({"role": side, "completed": args.completed, "at": now(),
                                                       "open_tool_gaps": [item["id"] for item in open_tool_gaps(record)]})
        record.pop("side_role")

    return edit(root, args.feature, set(ROLES), change)


def carve(root: Path, source: Record, globs: list[str], target: str, feature: str) -> None:
    """Record the carve-out on the giving lane; the hook and its brief then exclude those globs."""
    record = load(root, source["feature"])
    item = next(entry for entry in record.get("assignments", []) if entry["id"] == source["id"])
    item.setdefault("carved", []).extend({"glob": glob, "to": target, "feature": feature, "at": now()} for glob in globs)
    touch(record)
    save(root, record)


def claim_assignment(root: Path, args: argparse.Namespace) -> Record:
    for item in lanes.active_assignments(root):
        if item.get("id") == args.assignment:
            return {"assignment": item["id"], "feature": item["feature"], "role": item["role"], "paths": item.get("paths", []),
                    "note": "the path-guard hook binds this agent to the assignment and denies writes outside its paths"}
    raise TrackerError(f"unknown or released assignment {args.assignment}; ask the parent for a fresh brief")


def batch_lane(root: Path, plan: Record, number: int) -> list[str]:
    """A batch's lane plus the registry files it needs; the whole ownership when the batch names no paths."""
    lane = plans.batch_lane(plan, number)
    if not lane:
        print(f"warning: plan batch {number} names no paths inside the ownership; assigned the whole ownership. "
              "List the batch's files under **Files:**.", file=sys.stderr)
        return list(plan["ownership"])
    config = workspace_config(root, required=False)
    return lane + plans.registry_paths(config["registries"], lane) if config else lane


def next_batch(record: Record, number: int | None) -> bool:
    """Whether the one executor lane belongs to another plan batch, so batch `number` needs its own lane (#86)."""
    active = [item for item in record.get("assignments", []) if item["status"] == "active" and item["role"] == "implementer"]
    return number is not None and len(active) == 1 and active[0].get("batch") not in (None, number)


def fresh_assignment(root: Path, args: argparse.Namespace, reason: str = "brief --fresh") -> None:
    """A fresh agent (e.g. the next batch's executor) gets its own assignment: same paths, new ID to claim."""
    def change(record: Record) -> None:
        if args.role not in (record["current_role"], record.get("side_role")):
            raise TrackerError(f"the record is with the {record['current_role']}; run `handoff {record['feature']} --to {args.role} ...` first")
        items = record.setdefault("assignments", [])
        active = [item for item in items if item["status"] == "active" and item["role"] == args.role]
        number = briefs.plan_batch(record, args.batch) if args.role == "implementer" and getattr(args, "batch", None) else None
        # With parallel executors, only the brief's own batch lane is renewed; never another batch's (#78).
        if number is not None:
            mine = [item for item in active if item.get("batch") == number]
            if not mine and len(active) > 1:
                raise TrackerError(f"no lane for batch {number} among the parallel lanes; `spec-tracker assign {record['feature']} "
                                   f"--role implementer --from-plan --batch {number} --parallel --parent-confirmed` first")
            active = mine or active
        elif number is None and args.role == "implementer" and active and active[-1].get("batch") is not None:
            # A replacement for a stalled agent keeps its batch; without it the brief and `done` widen to every requirement.
            number = active[-1]["batch"]
        latest_plan = plans.latest(record, any_generation=True)
        carved: list[Record] = []
        new_batch = latest_plan is not None and next_batch(record, number)
        if new_batch:
            paths = batch_lane(root, latest_plan, number)
        elif active:
            paths = list(active[-1]["paths"])
            live = {item["id"] for item in lanes.active_assignments(root)}
            carved = [entry for entry in active[-1].get("carved", []) if entry["to"] in live]
        elif args.role in ("implementer", "fixer") and latest_plan:
            paths = list(latest_plan["ownership"])
        elif args.role in READ_ONLY_ROLES or args.role == "reviewer":
            paths = []
        else:
            raise TrackerError(f"no {args.role} assignment to renew; run `spec-tracker assign {record['feature']} --role {args.role} --paths ... --parent-confirmed`")
        for item in active:
            item.update(status="released", released_at=now(), released_by=reason)
        tree = record.get("worktree")
        items.append({"id": next_id(items, f"ASSIGN-{record['feature']}-"), "role": args.role, "paths": paths, "status": "active", "at": now(), "fresh": True,
                      **({"carved": carved} if carved else {}), **({"branch": tree["branch"]} if tree else {}),
                      **({"batch": number} if number is not None and (new_batch or any(item.get("batch") == number for item in active)) else {})})

    edit(root, args.feature, set(ROLES), change)


def brief(root: Path, args: argparse.Namespace) -> str:
    record = load(root, args.feature)
    number = None
    if args.role == "implementer":
        number = briefs.plan_batch(record, args.batch)
        override = early_gate(root, record, plan_batches(record, number, True), args.parent_confirmed, args.user_decision, "brief")
        if override:
            edit(root, args.feature, set(ROLES), lambda item: item.setdefault("dependency_overrides", []).append(override))
    if args.role in queues.ROLE_QUEUE:
        queue_slot(root, record, args)
    if args.fresh or (args.role == "implementer" and args.role == record["current_role"] and next_batch(record, number)):
        fresh_assignment(root, args, "brief --fresh" if args.fresh else f"brief: batch {number}")
    elif args.role in (record["current_role"], record.get("side_role")):
        # Every brief starts a new agent (a resumed agent keeps its claim), so a claimed assignment is reissued (#46, #63).
        own = briefs.assignment_for(record, args.role, "spec-tracker", args.batch) if any(
            item["status"] == "active" and item["role"] == args.role for item in record.get("assignments", [])) else None
        held = [own["id"]] if own else []
        if held and lanes.claimed(root, held[-1]):
            fresh_assignment(root, args, "brief: claimed by an earlier agent")
            print(f"warning: {held[-1]} was claimed by an earlier agent; issued a new assignment with the same paths for this brief. "
                  "To continue the earlier agent instead, resume it with SendMessage (no new brief).", file=sys.stderr)
    record = load(root, args.feature)
    stale = plans.stale_text(plans.latest(record))
    if stale and args.role in ("implementer", "fixer", "reviewer"):
        print(f"warning: {stale}", file=sys.stderr)
    others = [item for item in lanes.active_assignments(root) if item["feature"] != record["feature"]]
    return briefs.render(root, record, args.role, args.batch, args.final_batch, others, args.parent_confirmed)


def set_risk(root: Path, args: argparse.Namespace) -> Record:
    def change(record: Record) -> None:
        require_confirmation(args.parent_confirmed, "setting the risk tier")
        record["risk"] = args.tier

    return edit(root, args.feature, set(ROLES), change)


def follow_ups(root: Path, _args: argparse.Namespace) -> list[Record]:
    found = []
    for archived in (False, True):
        for path in sorted((root / "implementation" / ("archive" if archived else "active")).glob("*.json")):
            record = load(root, path.stem, archived=archived)
            found += [{"feature": record["feature"], "bug": item["id"], "severity": item["severity"], "title": item["title"],
                       "reason": item.get("follow_up", "")} for item in record["bugs"] if item["status"] == "follow_up"]
    return found


def workspace_config(root: Path, required: bool = True) -> Record | None:
    try:
        config = workspace.load(root)
    except workspace.WorkspaceError as error:
        raise TrackerError(str(error)) from error
    if config is None and required:
        raise TrackerError(f"no {workspace.CONFIG}: worktree mode is off (all specs share one working tree)")
    return config


def testing(root: Path, record: Record) -> bool:
    """The record's tester is at work: the record is with the tester and an agent claimed its assignment."""
    return "tester" in (record["current_role"], record.get("side_role")) and any(
        item["status"] == "active" and item["role"] == "tester" and lanes.claimed(root, item["id"]) for item in record.get("assignments", []))


def queue_slot(root: Path, record: Record, args: argparse.Namespace) -> None:
    """#77: reviewers and testers take slots of their queue's resource classes; a brief waits for the record's slot."""
    config = workspace_config(root, required=False)
    if config is None or args.role not in (record["current_role"], record.get("side_role")):
        return
    queue = queues.ROLE_QUEUE[args.role]
    state = queues.sync(root, config)
    item = queues.find(state, queue, record["feature"])
    if item is None or item["state"] in queues.TAKEN or (args.parent_confirmed and args.user_decision):
        return
    busy = [other["feature"] for other in state["queues"][queue]["items"] if other["state"] in queues.TAKEN and other["class"] == item["class"]]
    blocked = (record.get("pr") or {}).get("blocking")
    reason = f"its PR conflicts with main ({'; '.join(blocked)}): `tracker pr return {record['feature']} --parent-confirmed`" if blocked else (
        f"{', '.join(busy) or 'nobody'} holds the {item['class']} slots ({config['slots'][queue][item['class']]} in {workspace.CONFIG})")
    raise TrackerError(f"{queue} slot busy: {reason}. {record['feature']} is queued at position {queues.positions(state['queues'][queue]['items'])[record['feature']]}; "
                       f"run `tracker queue wait {queue} --feature {record['feature']}` as a background command and brief when it exits. "
                       "Keep implementing and reviewing other specs meanwhile. Override only with --parent-confirmed --user-decision \"<the user's words>\".")


def plan_repos(config: Record, record: Record) -> list[str]:
    named = {glob.split("/", 1)[0] for glob in (plans.latest(record, any_generation=True) or {}).get("ownership", [])}
    return [repo for repo in config["repos"] if repo in named] or list(config["repos"])


def dependency_base(root: Path, record: Record) -> str | None:
    """A spec that builds on an unmerged spec starts from that spec's branch."""
    targets = {f"{target:04d}-" for target in deps.prerequisites(root / record["specification"]["path"])}
    branches = sorted({other["worktree"]["branch"] for other in load_all(root)
                       if other["feature"][:5] in targets and other.get("worktree") and not other["worktree"].get("merged_at")})
    if len(branches) > 1:
        raise TrackerError(f"dependencies are on several unmerged branches ({', '.join(branches)}); pass --base <branch>")
    return branches[0] if branches else None


def worktree(root: Path, args: argparse.Namespace) -> Any:
    config = workspace_config(root)
    assert config is not None
    if args.action == "status":
        return worktree_status(root, config, args.feature)
    record = load(root, args.feature)
    require_confirmation(args.parent_confirmed, f"worktree {args.action}")
    tree = record.get("worktree") or {}
    try:
        if args.action == "create":
            branch = tree.get("branch") or workspace.branch_name(config, record["feature"])
            repos = args.repos or plan_repos(config, record)
            unknown = [repo for repo in repos if repo not in config["repos"]]
            if unknown:
                raise TrackerError(f"unknown repos {', '.join(unknown)}; {workspace.CONFIG} lists {', '.join(config['repos'])}")
            base = args.base or tree.get("base") or dependency_base(root, record) or config["main"]
            made = [workspace.create(root, config, repo, branch, base) for repo in repos]
            all_repos = [repo for repo in config["repos"] if repo in set(tree.get("repos", [])) | set(repos)]

            def change(item: Record) -> None:
                item["worktree"] = {**tree, "branch": branch, "repos": all_repos, "base": base, "created_at": tree.get("created_at") or now()}
                for lane in item.get("assignments", []):
                    if lane["status"] == "active":
                        lane["branch"] = branch

            edit(root, args.feature, set(ROLES), change)
            return {"feature": record["feature"], "branch": branch, "base": base, "checkouts": made}
        if not tree:
            raise TrackerError(f"{record['feature']} has no worktree; `tracker worktree create {record['feature']} --parent-confirmed` first")
        if args.action == "merge":
            return merge_worktree(root, config, record, tree)
        return {"feature": record["feature"], "removed": remove_worktree(root, config, tree, args.force, args.user_decision)}
    except workspace.WorkspaceError as error:
        raise TrackerError(str(error)) from error


def worktree_status(root: Path, config: Record, feature: str | None) -> Record:
    rows = []
    for record in [load(root, feature)] if feature else load_all(root):
        tree = record.get("worktree")
        for repo in tree["repos"] if tree else []:
            branch, main = tree["branch"], root / repo / config["main"]
            if not (root / repo / branch).is_dir():
                rows.append({"feature": record["feature"], "path": f"{repo}/{branch}", "state": "missing"})
                continue
            count = workspace.git(main, "rev-list", "--left-right", "--count", f"HEAD...{branch}").stdout.split()
            rows.append({"feature": record["feature"], "path": f"{repo}/{branch}", "status": record["status"],
                         "changes": len(workspace.dirty(root / repo / branch)), "ahead": int(count[1]), "behind": int(count[0]),
                         "merged": workspace.merged(main, branch)})
    return {"worktrees": rows, "testing": [record["feature"] for record in load_all(root) if testing(root, record)],
            "test_slots": config["test_slots"]}


def merge_worktree(root: Path, config: Record, record: Record, tree: Record) -> Record:
    """Merge in acceptance order: the gate must pass, every repo must merge cleanly, then all of them merge."""
    errors = gate_errors(root, record, "acceptance")
    if errors:
        raise TrackerError("merge after the acceptance gate passes: " + "; ".join(errors))
    branch = tree["branch"]
    clashes = []
    for repo in tree["repos"]:
        main = workspace.main_checkout(root, config, repo)
        workspace.checkpoint(root, repo, branch, f"{record['feature']} final")
        if workspace.git(main, "status", "--porcelain", "--untracked-files=no").stdout.strip():
            raise TrackerError(f"{repo}/{config['main']} has uncommitted changes; commit or stash them before merging")
        clashes += [f"{repo}/{name}" for name in workspace.conflicts(main, branch)]
    if clashes:
        repos = " and ".join(f"`git -C {repo}/{branch} rebase {config['main']}`" for repo in tree["repos"])
        raise TrackerError(f"merge conflicts: {', '.join(clashes)}. Nothing was merged. Resolve in the branch ({repos}, or assign the "
                           "fixer a conflict bug), rerun the focused tests, then merge again.")
    merged = []
    for repo in tree["repos"]:
        main = root / repo / config["main"]
        if not workspace.merged(main, branch):
            workspace.git(main, "merge", "--no-ff", "-m", f"Merge {branch}", branch)
            merged.append(repo)
    edit(root, record["feature"], set(ROLES), lambda item: item["worktree"].update(merged_at=now()))
    return {"feature": record["feature"], "branch": branch, "merged": merged,
            "next": "run `spec preflight` (it checks main), then `tracker archive`; dependent branches rebase onto main"}


def remove_worktree(root: Path, config: Record, tree: Record, force: bool, decision: str | None) -> list[str]:
    if force and not decision:
        raise TrackerError("--force discards unmerged work: it needs --user-decision \"<the user's words>\"")
    removed = []
    for repo in tree["repos"]:
        main, path = root / repo / config["main"], root / repo / tree["branch"]
        if not force and not workspace.merged(main, tree["branch"]):
            raise TrackerError(f"{repo}/{tree['branch']} is not merged into {config['main']}; merge it, or --force with a user decision")
        if path.is_dir():
            workspace.git(main, "worktree", "remove", *(["--force"] if force else []), str(path))
            removed.append(f"{repo}/{tree['branch']}")
        workspace.git(main, "branch", "-D" if force else "-d", tree["branch"], check=False)
    return removed


def spec_tree(root: Path, record: Record) -> tuple[Record, Record]:
    config = workspace_config(root)
    assert config is not None
    tree = record.get("worktree")
    if not tree or tree.get("removed_at"):
        raise TrackerError(f"{record['feature']} has no worktree; `tracker worktree create {record['feature']} --parent-confirmed` first")
    return config, tree


def open_records(root: Path) -> list[Record]:
    return [record for record in load_all(root) if (record.get("pr") or {}).get("state") == "open"
            and record.get("worktree") and not record["worktree"].get("removed_at")]


def writer_conflicts(root: Path, config: Record, record: Record) -> list[str]:
    tree = record["worktree"]
    return [f"{repo}/{name}" for repo in tree["repos"] for name in workspace.conflicts(root / repo / config["main"], tree["branch"])]


def recheck_writers(root: Path, config: Record) -> None:
    """Specs still with their writer (no PR yet): mark the ones main now conflicts with, so `next` tells the writer to
    merge main in the round it is already in, instead of finding out at handoff or in verify."""
    for record in load_all(root):
        tree = record.get("worktree")
        if record["current_role"] not in ("implementer", "fixer") or not tree or tree.get("removed_at") or (record.get("pr") or {}).get("state") == "open":
            continue
        files = writer_conflicts(root, config, record)
        if files or record.get("main_conflict"):
            if files:
                record["main_conflict"] = {"files": files, "at": now()}
            else:
                record.pop("main_conflict", None)
            save(root, record)


def recheck(root: Path, config: Record) -> list[Record]:
    """Re-check every open PR against current main (merge-tree, numbered files, `hooks.pr_check`); store the result on each
    record and return the PRs that now conflict, so they go back to a writer before review or test. With `merge_train`
    a conflict alone doesn't block: review and test go on, and the merge queue head merges main (a conflict there returns it)."""
    recheck_writers(root, config)
    records = open_records(root)
    report = ci.check_branches(root, config, records)
    flagged = []
    for record in records:
        found = report[record["feature"]]
        blocking = ci.blocking(found)
        if config.get("merge_train"):
            # Merge train: a conflict with main is resolved once, when the spec reaches the merge queue head, not after every merge.
            blocking = [item for item in blocking if item not in {f"{repo}/{name}" for repo, files in found["conflicts"].items() for name in files}]
        pr = record["pr"]
        pr.update(conflicts=found["conflicts"], findings=found["findings"], checked_at=now(), checked_main=found["main_shas"], blocking=blocking)
        pr["repos"] = {repo: ci.stats(root, config, repo, record["worktree"]["branch"]) for repo in record["worktree"]["repos"]}
        save(root, record)
        if blocking:
            flagged.append({"feature": record["feature"], "status": record["status"], "role": record["current_role"], "blocking": blocking,
                            "next": f"`tracker pr return {record['feature']} --parent-confirmed`"})
    return flagged


def ci_round(root: Path, feature: str, roles: set[str], tier: str, prepare: Callable[[Record, Record, Record], None] | None = None,
             retries: int = 0) -> tuple[Record, Record | None]:
    """Run a CI tier outside the project lock (it may take minutes), then record it as check `ci-<tier>` on the record.
    Refuses when the record changed role or the branch moved meanwhile."""
    with project_lock(root):
        record = load(root, feature)
        require_role(record, roles)
        config, tree = spec_tree(root, record)
        if prepare:
            prepare(record, config, tree)
        if tier not in config["ci"]:
            return record, None
        before = ci.heads(root, config, tree["repos"], tree["branch"])
        edit(root, feature, set(ROLES), lambda item: item.setdefault("pr", {}).update(ci_running={"tier": tier, "at": now()}))
    result = ci.run(root, config, record["feature"], tree["branch"], tree["repos"], tier, now(), retries)
    with project_lock(root):
        record = load(root, feature)
        record.get("pr", {}).pop("ci_running", None)
        if result is not None:
            record["checks"].append(ci.check_entry(result, record))
        touch(record)
        save(root, record)
        if record["current_role"] not in roles and record.get("side_role") not in roles:
            raise TrackerError(f"{feature} moved to the {record['current_role']} while CI ran; nothing else was changed")
        if ci.heads(root, config, tree["repos"], tree["branch"]) != before:
            raise TrackerError(f"{tree['branch']} moved while CI ran; commit, then run it again")
    return record, result


def pr_open(root: Path, args: argparse.Namespace) -> Record:
    """The writer's handoff to review in worktree mode: the branch carries commits, merges cleanly into main, passes the
    project PR checks and the fast CI tier. A refusal keeps the record with the writer."""
    warnings: list[str] = []

    def prepare(record: Record, config: Record, tree: Record) -> None:
        feature, branch = record["feature"], tree["branch"]
        if record.get("side_role"):
            raise TrackerError(f"the {record['side_role']} still works alongside; it runs `tracker join {feature} --completed \"...\"` first")
        writers = [item["id"] for item in record.get("assignments", []) if item["status"] == "active" and item["role"] == "implementer"]
        if len(writers) > 1:
            raise TrackerError(f"parallel executors still hold lanes ({', '.join(writers)}); each ends with `tracker join {feature} --assignment <ID>`, the last one opens the PR")
        for repo in tree["repos"]:
            workspace.checkpoint(root, repo, branch, f"{feature} {record['current_role']} {generation(record)}")
        if not any(ci.stats(root, config, repo, branch)["ahead"] for repo in tree["repos"]):
            raise TrackerError(f"no commits on {branch} in {', '.join(tree['repos'])}: nothing to review")
        errors = gate_errors(root, record, "ready-test", exempt_roles=("tester", "reviewer"), exempt_checks=ci.names(config))
        if config["ci"].get("fast"):
            # The fast CI tier this command runs next is the writer's verification.
            errors = [error for error in errors if error != "no verification check has passed"]
        if record["current_role"] == "fixer" and any(item["status"] in {"open", "assigned"} for item in record["bugs"]):
            errors.append("bugs are still open or assigned (`tracker bug fixed` each one)")
        if errors:
            raise TrackerError("pr open blocked: " + "; ".join(errors))
        found = ci.check_branches(root, config, [record] + [other for other in open_records(root) if other["feature"] != feature], feature)[feature]
        blocking = ci.blocking(found)
        if blocking:
            merges = " and ".join(f"`git -C {repo}/{branch} merge {config['main']}`" for repo in tree["repos"])
            raise TrackerError(f"pr open refused, the record stays with the {record['current_role']}: {'; '.join(blocking)}. "
                               f"Conflicts: {merges}, resolve, rerun the focused tests, then `pr open` again.")
        warnings.extend(item["text"] for item in found["findings"] if item["kind"] == "branch")

    record, result = ci_round(root, args.feature, {"implementer", "fixer"}, "fast", prepare)
    if result is not None and result["result"] != "passed":
        raise TrackerError(ci.failure_text(result) + f". The record stays with the {record['current_role']}: fix it and run `pr open` again.")
    with project_lock(root):
        config, tree = spec_tree(root, record)
        source = record["current_role"]
        summary_ = handoff(root, argparse.Namespace(feature=args.feature, to="tester" if args.light else "reviewer", completed=args.completed,
                                                    remaining=args.remaining, checks_not_run=args.checks_not_run, user_decision=None,
                                                    question=None, reason=None, parent_confirmed=False, via_pr=True, light=args.light))

        def opened(item: Record) -> None:
            pr = item.setdefault("pr", {})
            pr.update(state="open", opened_at=pr.get("opened_at") if pr.get("state") == "open" else now(), merged_at=None,
                      rounds=int(pr.get("rounds", 0)) + 1, conflicts={}, findings=[], blocking=[], checked_at=now())
            pr["repos"] = {repo: ci.stats(root, config, repo, tree["branch"]) for repo in tree["repos"]}
            pr.setdefault("history", []).append({"event": "opened", "role": source, "generation": generation(item), "at": now()})

        edit(root, args.feature, set(ROLES), opened)
        queues.sync(root, config)
    return {**summary_, "pr": "open", "ci": f"passed ({result['log']})" if result else "no ci.fast tier in workspace.json",
            **({"warnings": warnings} if warnings else {})}


def ci_command(root: Path, args: argparse.Namespace) -> Record:
    with project_lock(root):
        record = load(root, args.feature)
        if record["current_role"] == "parent":
            require_confirmation(args.parent_confirmed, "running CI as the parent")
        config, _ = spec_tree(root, record)
        if args.tier not in config["ci"]:
            raise TrackerError(f"no ci tier {args.tier!r} in {workspace.CONFIG}; tiers: {', '.join(config['ci']) or 'none'}")
    record, result = ci_round(root, args.feature, set(ROLES), args.tier)
    assert result is not None
    if result["result"] != "passed":
        raise TrackerError(ci.failure_text(result))
    return {"feature": record["feature"], "check": f"ci-{args.tier}", "result": "passed", "log": result["log"], "commands": result["commands"]}


def fast_ci(record: Record) -> Record:
    latest = next((item for item in reversed(record["checks"]) if item["name"] == "ci-fast" and item.get("ci")), None)
    running = (record.get("pr") or {}).get("ci_running")
    if running and (latest is None or latest["at"] < running["at"]):
        return {"result": "running", "branch_shas": {}, "main_shas": {}, "at": running["at"], "log": None, "commands": []}
    if latest is None:
        return {"result": "not_run", "branch_shas": {}, "main_shas": {}, "at": None, "log": None, "commands": []}
    data = latest["ci"]
    return {"result": latest["result"], "branch_shas": data["branch_shas"], "main_shas": data["main_shas"], "at": latest["at"],
            "log": data["log"], "commands": data["commands"]}


def pr_view(record: Record, state: Record) -> Record:
    pr = record["pr"]
    return {"feature": record["feature"], "spec_id": record["feature"][:4], "title": record.get("title", ""), "state": pr.get("state", "open"),
            "opened_at": pr.get("opened_at"), "merged_at": pr.get("merged_at"), "record_status": record["status"],
            "current_role": record["current_role"], "repos": pr.get("repos", {}), "fast_ci": fast_ci(record),
            "review_rounds": int(pr.get("rounds", 0)), "queue": queues.placement(state, record["feature"]),
            "blocking": pr.get("blocking", []), "findings": pr.get("findings", []), "checked_at": pr.get("checked_at")}


def pr_command(root: Path, args: argparse.Namespace) -> Any:
    if args.action == "open":
        return pr_open(root, args)
    with project_lock(root):
        config = workspace_config(root)
        assert config is not None
        if args.action == "return":
            return pr_return(root, config, args)
        recheck(root, config)
        state = queues.sync(root, config)
        records = load_all(root)
        if args.feature:
            records = [load(root, args.feature)] if record_path(root, args.feature).exists() else [load(root, args.feature, archived=True)]
        else:
            records += [load(root, path.stem, archived=True) for path in sorted((root / "implementation" / "archive").glob("*.json"))]
        return {"prs": [pr_view(record, state) for record in records if record.get("pr")]}


def return_to_fixer(root: Path, feature: str, title: str, evidence: str, rereview: bool) -> Record:
    """Merge queue and conflict re-check: the record goes to the fixer with an assigned bug (the parent then assigns the
    fixer's lane and briefs it). An agent's merge resolution also needs a fresh focused review before it merges."""
    config = workspace_config(root)

    def change(record: Record) -> None:
        tree = record["worktree"]
        bugs = record["bugs"]
        bugs.append({"id": next_id(bugs, f"BUG-{feature}-"), "title": title, "status": "assigned", "severity": "high", "found_by": "merge-queue",
                     "spec_ref": "merge queue", "environment": f"branch {tree['branch']} against current main",
                     "reproduction": f"merge main into {tree['branch']} in {', '.join(tree['repos'])} and run the fast CI tier",
                     "expected": "merges cleanly and passes the fast CI tier", "actual": title, "evidence": evidence,
                     "assigned_fixer": "fixer", "fix": "", "regression": "", "retest": ""})
        if not rereview:
            # A CI failure may be a flake: closing the bug as not a bug restores this snapshot while the branch is unchanged.
            bugs[-1]["restore"] = {"generation": generation(record), "requirements": json.loads(json.dumps(record["requirements"])),
                                   "status": record["status"], "branch_shas": ci.heads(root, config, tree["repos"], tree["branch"])}
        if generation_has_work(record):
            bump_generation(record, f"merge queue: {title}")
        fixround.start(root, config, record)
        for item in record.get("assignments", []):
            if item["status"] == "active":
                item.update(status="released", released_at=now(), released_by="merge-queue")
        record.pop("side_role", None)
        record.update(current_role="fixer", status="fixing")
        record["handoff"] = {"from": "parent", "completed": f"merge queue: {title}", "remaining": f"fix {bugs[-1]['id']}, then `tracker pr open`",
                             "checks_not_run": "", "next_role": "fixer"}
        if rereview:
            record["rereview_required"] = {"reason": title, "at": now()}
        pr = record.setdefault("pr", {"state": "open", "opened_at": now(), "rounds": 0})
        pr.setdefault("history", []).append({"event": "returned", "reason": title, "at": now()})

    result = edit(root, feature, set(ROLES), change)
    bug = load(root, feature)["bugs"][-1]["id"]
    return {**result, "bug": bug, "next": f"`tracker assign {feature} --role fixer --from-plan --parent-confirmed`, then "
                                          f"`tracker brief {feature} --role fixer` (bug {bug})"}


def pr_return(root: Path, config: Record, args: argparse.Namespace) -> Record:
    require_confirmation(args.parent_confirmed, "returning a PR to the fixer")
    record = load(root, args.feature)
    spec_tree(root, record)
    blocking = (record.get("pr") or {}).get("blocking") or []
    if not args.reason and not blocking:
        raise TrackerError(f"{record['feature']}'s PR has no recorded conflict; run `tracker pr status` to re-check, or pass --reason")
    title = args.reason or f"conflicts with main: {'; '.join(blocking)}"
    return return_to_fixer(root, record["feature"], title[:300], "; ".join(blocking) or args.reason, rereview=True)


def wait_time(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(workspace.seconds(value, "--timeout"))
    except workspace.WorkspaceError as error:
        raise TrackerError(str(error).replace(f"{workspace.CONFIG}: ", "")) from error


WAIT_POLL = 2.0


def queue_wait(root: Path, config: Record, args: argparse.Namespace) -> Record:
    limit = wait_time(args.timeout)
    deadline = None if limit is None else time.monotonic() + limit
    while True:
        with project_lock(root):
            state = queues.sync(root, config)
            item = queues.ready(state, args.queue, args.feature)
            if item is None and args.feature and queues.find(state, args.queue, args.feature) is None:
                record = load(root, args.feature)
                raise TrackerError(f"{args.feature} is not in the {args.queue} queue (status {record['status']}, with the {record['current_role']})"
                                   + ("; `tracker queue add merge <feature> --parent-confirmed` after gate acceptance" if args.queue == "merge" else ""))
        if item is not None:
            role = queues.QUEUE_ROLE[args.queue]
            follow = (f"`tracker queue run merge --parent-confirmed`" if args.queue == "merge"
                      else f"`tracker brief {item['feature']} --role {role}` to a fresh {role} (or resume the earlier one)")
            return {"queue": args.queue, **item, "next": follow}
        if deadline is not None and time.monotonic() >= deadline:
            raise TrackerError(f"timed out after {args.timeout} waiting for a {args.queue} slot" + (f" for {args.feature}" if args.feature else ""))
        time.sleep(WAIT_POLL)


def queue_hold(root: Path, config: Record, args: argparse.Namespace) -> Record:
    """Writers are in no queue, so a writer's run of a shared resource (the stack) holds a slot like a tester would."""
    queue_class = args.slot_class or workspace.default_class(config, args.queue)
    if queue_class not in config["slots"][args.queue]:
        raise TrackerError(f"unknown {args.queue} class {queue_class}; {workspace.CONFIG} slots: {', '.join(config['slots'][args.queue])}")
    load(root, args.feature)
    limit = wait_time(args.timeout)
    deadline = None if limit is None else time.monotonic() + limit
    shown = args.run if isinstance(args.run, str) else shlex.join(args.run)
    hold = {"feature": args.feature, "class": queue_class, "pid": os.getpid(), "command": shown}
    while True:
        with project_lock(root):
            state = queues.sync(root, config)
            own = [item for item in state["queues"][args.queue]["items"]
                   if item["feature"] == args.feature and item["class"] == queue_class and item["state"] in queues.TAKEN]
            if own:
                hold = {}  # the spec's own tester already holds a slot of this class: run in it
                break
            if queues.free(state, config, args.queue, queue_class):
                state["queues"][args.queue].setdefault("holds", []).append({**hold, "since": now()})
                queues.save(root, state)
                break
        if deadline is not None and time.monotonic() >= deadline:
            raise TrackerError(f"timed out after {args.timeout} waiting for a {args.queue} {queue_class} slot; "
                               f"`tracker queue status` shows who holds them. Keep working and retry later")
        time.sleep(WAIT_POLL)
    started = time.monotonic()
    try:
        code = subprocess.run(args.run, shell=isinstance(args.run, str), stdout=sys.stderr, check=False).returncode
    finally:
        if hold:
            with project_lock(root):
                state = queues.load(root)
                state["queues"][args.queue]["holds"] = [item for item in state["queues"][args.queue].get("holds", []) if item["pid"] != hold["pid"]]
                queues.save(root, state)
                queues.sync(root, config)
    if code:
        raise TrackerError(f"`{shown}` exited {code} (the {args.queue} {queue_class} slot is free again)")
    return {"queue": args.queue, "class": queue_class, "command": shown, "exit": 0, "seconds": round(time.monotonic() - started, 1),
            **({} if hold else {"slot": "the spec's own"})}


def queue_command(root: Path, args: argparse.Namespace) -> Any:
    config = workspace_config(root)
    assert config is not None
    if args.action == "wait":
        return queue_wait(root, config, args)
    if args.action == "run":
        return merge_run(root, config, args)
    if args.action == "hold":
        return queue_hold(root, config, args)
    with project_lock(root):
        if args.action == "status":
            state = queues.sync(root, config)
            return queues.view(state, config, load_all(root), root)
        return queue_add(root, config, args)


def capacity_command(root: Path, _args: argparse.Namespace) -> Record:
    config = workspace_config(root)
    assert config is not None
    with project_lock(root):
        state = queues.sync(root, config)
        view = queues.view(state, config, load_all(root), root)["queues"]
    classes = {}
    for queue, data in view.items():
        for name, cap in data["slots"].items():
            used = sum(1 for item in data["holders"] if item["class"] == name) + sum(1 for hold in data.get("holds", []) if hold["class"] == name)
            auto = (data.get("auto") or {}).get(name)
            classes[f"{queue}.{name}"] = {"used": used, "max": cap, **({"min": auto["min"], "more_now": auto["extra"], "limit": auto.get("limit")}
                                                                       if auto else {"mode": "fixed"})}
    return {"machine": capacity.machine(), "reserve": config["capacity"], "classes": classes}


def queue_add(root: Path, config: Record, args: argparse.Namespace) -> Record:
    require_confirmation(args.parent_confirmed, "queue add")
    record = load(root, args.feature)
    slots = config["slots"][args.queue]
    if args.slot_class and args.slot_class not in slots:
        raise TrackerError(f"unknown {args.queue} class {args.slot_class}; {workspace.CONFIG} slots: {', '.join(slots)}")
    if args.queue == "merge":
        require_role(record, {"parent"})
        if record.get("merge_hold"):
            edit(root, record["feature"], set(ROLES), lambda item: item.pop("merge_hold", None))
        _, tree = spec_tree(root, record)
        errors = gate_errors(root, record, "acceptance")
        if errors:
            raise TrackerError("merge queue after the acceptance gate passes: " + "; ".join(errors))
        if (record.get("pr") or {}).get("state") != "open":
            edit(root, record["feature"], set(ROLES), lambda item: item.setdefault("pr", {}).update(
                state="open", opened_at=now(), merged_at=None, rounds=int((item.get("pr") or {}).get("rounds", 0))))
    elif not queues.wanted(args.queue, record):
        raise TrackerError(f"{record['feature']} is {record['status']} with the {record['current_role']}; the {args.queue} queue takes records "
                           f"handed to the {queues.QUEUE_ROLE[args.queue]} (they join it automatically)")
    state = queues.sync(root, config)
    item = queues.enqueue(state, args.queue, record["feature"], args.slot_class or workspace.default_class(config, args.queue), args.priority, now())
    if args.slot_class:
        item["class"] = args.slot_class
    item["priority"] = args.priority if args.priority else item.get("priority", 0)
    queues.save(root, state)
    if args.slot_class and args.queue != "merge":
        edit(root, record["feature"], set(ROLES), lambda item: [lane.update(slot_class=args.slot_class) for lane in item.get("assignments", [])
                                                               if lane["status"] == "active" and lane["role"] == queues.QUEUE_ROLE[args.queue]])
    state = queues.sync(root, config)
    item = queues.find(state, args.queue, record["feature"]) or {}
    return {"queue": args.queue, **item, "position": queues.positions(state["queues"][args.queue]["items"]).get(record["feature"]),
            "next": f"`tracker queue wait {args.queue} --feature {record['feature']}` (background)"}


def merge_outcome(root: Path, config: Record, feature: str, result: str, detail: Record) -> None:
    state = queues.load(root)
    state["queues"]["merge"]["items"] = [item for item in state["queues"]["merge"]["items"] if item["feature"] != feature]
    state["queues"]["merge"]["last"] = {"feature": feature, "result": result, "at": now(), **detail}
    queues.save(root, state)
    queues.sync(root, config)


def changed_files(root: Path, config: Record, record: Record) -> set[str]:
    tree = record["worktree"]
    return {f"{repo}/{name}" for repo in tree["repos"]
            for name in workspace.git(root / repo / config["main"], "diff", "--name-only", f"{config['main']}...{tree['branch']}").stdout.split()}


def train_wait(root: Path, config: Record, record: Record) -> Record | None:
    """Merge train: a spec the queue sent back for a conflict keeps its turn. A later spec that touches the same files
    waits for it, so its fix isn't undone by a new conflict; one that touches other files merges."""
    mine = None
    for other in load_all(root):
        if not other.get("merge_hold") or other["feature"] == record["feature"] or not other.get("worktree"):
            continue
        mine = changed_files(root, config, record) if mine is None else mine
        shared = sorted(mine & changed_files(root, config, other))
        if shared:
            return {"behind": other["feature"], "files": shared}
    return None


def merge_run(root: Path, config: Record, args: argparse.Namespace) -> Record:
    """One merge-queue item: merge main into the spec branch (a conflict returns it to the fixer), the fast tier and
    `hooks.pre_merge` on the merged tree (a failure returns it too), then fast-forward main, archive, re-check open PRs,
    and run `hooks.post_merge` on main."""
    require_confirmation(args.parent_confirmed, "queue run merge")
    with project_lock(root):
        state = queues.sync(root, config)
        items = state["queues"]["merge"]["items"]
        running = next((item for item in items if item["state"] == "running"), None)
        if running:
            raise TrackerError(f"merge queue busy: {running['feature']} is merging since {running['started_at']} "
                               f"(a dead run frees after the lease, {config['lease']}s)")
        head = next((item for item in queues.ordered(items) if item["state"] == "granted"), None)
        if head is None:
            return {"result": None, "message": "merge queue is empty"}
        feature = head["feature"]
        record = load(root, feature)
        _, tree = spec_tree(root, record)
        branch = tree["branch"]
        errors = gate_errors(root, record, "acceptance")
        if errors:
            merge_outcome(root, config, feature, "blocked", {"errors": errors})
            raise TrackerError(f"{feature} left the merge queue, its acceptance gate fails: " + "; ".join(errors))
        behind = train_wait(root, config, record) if config.get("merge_train") else None
        if behind:
            return {"feature": feature, "result": "waiting", **behind,
                    "next": f"{feature} keeps its place; `tracker merge` again once {behind['behind']} is back in the merge queue"}
        clashes = [f"{repo}/{name}" for repo in tree["repos"] for name in workspace.conflicts(root / repo / config["main"], branch)]
        if clashes:
            if config.get("merge_train"):
                edit(root, feature, set(ROLES), lambda item: item.update(merge_hold=now()))
            returned = return_to_fixer(root, feature, f"merge conflict with main in {', '.join(clashes)}",
                                       f"git merge-tree against main conflicts in {', '.join(clashes)}; merge main into the branch and resolve",
                                       rereview=True)
            merge_outcome(root, config, feature, "conflict", {"files": clashes})
            return {"feature": feature, "result": "conflict", "files": clashes, "bug": returned["bug"], "next": returned["next"],
                    "queue_next": next_merge(root, config)}
        for repo in tree["repos"]:
            checkout = root / repo / branch
            if workspace.git(root / repo / config["main"], "status", "--porcelain", "--untracked-files=no").stdout.strip():
                raise TrackerError(f"{repo}/{config['main']} has uncommitted changes; commit or stash them before merging")
            workspace.checkpoint(root, repo, branch, f"{feature} final")
            if not workspace.merged(checkout, config["main"]):
                workspace.git(checkout, "merge", "--no-edit", "-m", f"Merge {config['main']} into {branch}", config["main"])
        head.update(state="running", started_at=now())
        queues.save(root, state)
    try:
        record, result = ci_round(root, feature, {"parent"}, "fast", retries=ci.MERGE_RETRIES)
    except (TrackerError, workspace.WorkspaceError):
        with project_lock(root):
            state = queues.load(root)
            for item in state["queues"]["merge"]["items"]:
                if item["feature"] == feature and item["state"] == "running":
                    item.update(state="granted")
                    item.pop("started_at", None)
            queues.save(root, state)
        raise
    hooks = ci.run_hooks(root, config, "pre_merge", feature, branch) if result is None or result["result"] == "passed" else []
    failed = hooks[-1] if hooks and hooks[-1]["exit"] else None
    red = ci.red_on_main(root, config, result["failed"], feature) if result and result["result"] != "passed" else None
    if red:
        # The base already fails the same way: not this spec's bug. The item waits in the queue until main is fixed.
        with project_lock(root):
            state = queues.load(root)
            for item in state["queues"]["merge"]["items"]:
                if item["feature"] == feature and item["state"] == "running":
                    item.update(state="granted")
                    item.pop("started_at", None)
            state["queues"]["merge"]["last"] = {"feature": feature, "result": "main_red", "at": now(), "main": red}
            queues.save(root, state)
            record = load(root, feature)
            latest = next(item for item in reversed(record["checks"]) if item["name"] == "ci-fast")
            latest["main_red"] = red  # main's failure, not the spec's: it neither blocks the gate nor returns the spec
            save(root, record)
        return {"feature": feature, "result": "main_red", "failure": ci.failure_text(result), "main": red,
                "next": f"main fails `{red['command']}` too ({red['repo']}/{config['main']} exited {red['exit']}): fix main first "
                        "(its own spec or a fix with the user's decision), then `tracker queue run merge --parent-confirmed` again; "
                        f"{feature} keeps its place"}
    with project_lock(root):
        if (result and result["result"] != "passed") or failed:
            title = ci.failure_text(result) if result and result["result"] != "passed" else \
                f"pre_merge hook `{failed['command']}` exited {failed['exit']}: {failed.get('tail', '')}" if failed else ""
            returned = return_to_fixer(root, feature, f"after merging main: {title}"[:300], title, rereview=False)
            merge_outcome(root, config, feature, "ci_failed", {"log": result["log"] if result else None})
            return {"feature": feature, "result": "ci_failed", "failure": title, "bug": returned["bug"], "next": returned["next"],
                    "queue_next": next_merge(root, config)}
        snapshot = {repo: ci.stats(root, config, repo, branch) for repo in tree["repos"]}
        for repo in tree["repos"]:
            workspace.git(root / repo / config["main"], "merge", "--ff-only", branch)

        def merged(item: Record) -> None:
            item["worktree"]["merged_at"] = now()
            pr = item.setdefault("pr", {"opened_at": now(), "rounds": 0})
            pr.update(state="merged", merged_at=now(), repos=snapshot, blocking=[], conflicts={})
            pr.setdefault("history", []).append({"event": "merged", "at": now()})

        edit(root, feature, set(ROLES), merged)
        archived = archive(root, argparse.Namespace(feature=feature, parent_confirmed=True))
        spec_archived = spec_archive(root, feature)
        merge_outcome(root, config, feature, "merged", {})
        flagged = recheck(root, config)
        queues.sync(root, config)
    post = ci.run_hooks(root, config, "post_merge", feature, None)
    flaky = [item for item in (result or {}).get("commands", []) if item.get("flaky")]
    return {"feature": feature, "result": "merged", **({"flaky": flaky} if flaky else {}), "removed_worktrees": archived.get("removed_worktrees", []), "spec_archive": spec_archived,
            "pre_merge": hooks, "post_merge": post, "conflicting_prs": flagged, "queue_next": next_merge(root, config)}


def spec_archive(root: Path, feature: str) -> str:
    process = subprocess.run([sys.executable, str(briefs.SPEC_CLI), "--json", "archive", str(int(feature[:4])), "--parent-confirmed"],
                             cwd=root, capture_output=True, text=True)
    if process.returncode == 0:
        return "archived"
    return f"failed, run `spec archive {int(feature[:4])} --parent-confirmed`: {(process.stdout or process.stderr).strip()[-300:]}"


def next_merge(root: Path, config: Record) -> Record | None:
    with project_lock(root):
        state = queues.sync(root, config)
    item = next((item for item in queues.ordered(state["queues"]["merge"]["items"]) if item["state"] == "granted"), None)
    return {"feature": item["feature"], "next": "`tracker queue run merge --parent-confirmed`"} if item else None


def ui_command(root: Path, args: argparse.Namespace) -> None:
    try:
        from tracker_ui import server  # noqa: PLC0415 (optional dashboard package)
    except ImportError as error:
        if (error.name or "").split(".")[0] != "tracker_ui":
            raise
        raise TrackerError(f"the dashboard package is missing: {Path(__file__).resolve().parent / 'tracker_ui'} (tracker_ui/server.py); "
                           "update the plugin") from error
    if not args.no_open:
        threading.Timer(1.0, webbrowser.open, (f"http://{args.host}:{args.port}/",)).start()
    server.main(root, args.port, args.host)
    return None


def status(root: Path, args: argparse.Namespace) -> Any:
    if getattr(args, "feature", None):
        return summary(load(root, args.feature), root)
    return [summary(record, root) for record in load_all(root)]


# The simple flow (worktree mode) --------------------------------------------------------------------------------
# Agents act through their assignment: `tracker ASSIGN-... <verb>`; the assignment names the spec and the role.
# The parent runs `tracker next`: it advances every spec as far as the tracker can, and returns only the actions
# that need the orchestrator (launch an agent with a ready brief, answer a question, ask the user, run a merge).

ISSUE_AGAIN = 15 * 60  # an issued brief nobody claimed within this time is issued again
WRITER_CAP = 2         # specs with a writer at work at once (implementer or fixer); workspace.json "writers" overrides


def namespace(**values: Any) -> argparse.Namespace:
    """Arguments for an existing command handler, with the defaults their parsers give."""
    defaults = {"parent_confirmed": False, "user_decision": None, "question": None, "reason": None, "checks_not_run": "None",
                "light": None, "as_role": None, "via_pr": False, "completed": None, "remaining": None}
    return argparse.Namespace(**{**defaults, **values})


def find_lane(root: Path, assignment: str) -> tuple[Record, Record]:
    for record in load_all(root):
        for lane in record.get("assignments", []):
            if lane["id"] == assignment:
                if lane["status"] != "active":
                    raise TrackerError(f"{assignment} was released ({lane.get('released_by', 'by the parent')}); stop and report to the parent")
                return record, lane
    raise TrackerError(f"unknown assignment {assignment}; use the ID from your brief's Assignment line")


def as_role(record: Record, lane: Record) -> str | None:
    return lane["role"] if verifying(record) and lane["role"] in ("reviewer", "tester") else None


def batch_requirements(record: Record, lane: Record) -> list[str]:
    plan = plans.latest(record, any_generation=True)
    if plan and lane.get("batch"):
        return list(plans.batch(plan, int(lane["batch"]))["requirements"])
    return [item["id"] for item in record["requirements"] if not item["implemented"]]


def pr_ready(root: Path, record: Record) -> bool:
    """Worktree mode with a fast CI tier: a writer's `done` opens the PR; otherwise it hands off to review directly."""
    config = workspace_config(root, required=False)
    tree = record.get("worktree")
    return bool(config and config["ci"].get("fast") and tree and not tree.get("removed_at"))


def agent_done(root: Path, record: Record, lane: Record, args: argparse.Namespace) -> Any:
    feature, role, summary_ = record["feature"], lane["role"], args.summary
    for entry in args.passed or []:
        name, _, evidence = entry.partition(":")
        if not evidence.strip():
            raise TrackerError(f"--passed needs the evidence after the colon: \"{name.strip()}: <command and what it showed>\"")
        with project_lock(root):
            check(root, namespace(feature=feature, action="add", name=name.strip(), method="ran", result="passed",
                                  evidence=evidence.strip(), as_role=as_role(record, lane)))
    for entry in args.not_run or []:
        name, _, why = entry.partition(":")
        with project_lock(root):
            check(root, namespace(feature=feature, action="add", name=name.strip(), method="not run", result="not_run",
                                  evidence=why.strip() or "not run", as_role=as_role(record, lane)))
    if role == "planner":
        with project_lock(root):
            return handoff(root, namespace(feature=feature, to="parent", completed=summary_, remaining="executor batches"))
    if role == "implementer":
        with project_lock(root):
            for rid in batch_requirements(record, lane):
                item = find_item(load(root, feature), "requirements", rid)
                if not item["implemented"]:
                    requirement(root, namespace(feature=feature, action="implemented", id=rid, evidence=summary_, location="", evidence_from=None))
            record = load(root, feature)
            siblings = [item for item in record.get("assignments", []) if item["status"] == "active" and item["role"] == "implementer" and item["id"] != lane["id"]]
            left = [item["id"] for item in record["requirements"] if not item["implemented"]]
            if siblings or left:
                join(root, namespace(feature=feature, assignment=lane["id"], completed=summary_))
                return {"feature": feature, "result": "batch done", "remaining": left, "next": "stop here; the parent starts the next batch"}
        if not pr_ready(root, record):
            with project_lock(root):
                return handoff(root, namespace(feature=feature, to="reviewer", completed=summary_, remaining="review"))
        return pr_open(root, namespace(feature=feature, completed=summary_, remaining="verify"))
    if role == "fixer" and not pr_ready(root, record):
        with project_lock(root):
            return handoff(root, namespace(feature=feature, to="reviewer", completed=summary_, remaining="review the fix"))
    if role == "fixer":
        config = workspace_config(root)
        with project_lock(root):
            for repo in record["worktree"]["repos"]:
                workspace.checkpoint(root, repo, record["worktree"]["branch"], f"{feature} fixer {generation(record)}")
            errors, _ = fixround.light_errors(root, config, load(root, feature))
        light = None if errors else "small low-severity fix (measured by the tracker)"
        return {**pr_open(root, namespace(feature=feature, completed=summary_, remaining="verify the fix", light=light)),
                "verify": "light: straight to retest" if light else f"full: {'; '.join(errors)}"}
    with project_lock(root):
        if role == "toolsmith":
            if record.get("side_role") == "toolsmith":
                return join(root, namespace(feature=feature, assignment=None, completed=summary_))
            return handoff(root, namespace(feature=feature, to="tester", completed=summary_, remaining="test with the new tools"))
        name = "code-review" if role == "reviewer" else "independent-test"
        check(root, namespace(feature=feature, action="add", name=name, method=f"{role} round", result="passed", evidence=summary_,
                              as_role=as_role(record, lane)))
        record = load(root, feature)
        clean = not open_tool_gaps(record) and not any(item["status"] in {"open", "assigned"} for item in record["bugs"])
        target = "tester" if role == "reviewer" and not verifying(record) and clean else "parent"
        return handoff(root, namespace(feature=feature, to=target, completed=summary_, remaining="next round" if target == "tester" else "parent decides",
                                       as_role=as_role(record, lane)))


def agent_command(root: Path, args: argparse.Namespace) -> Any:
    record, lane = find_lane(root, args.assignment)
    feature, role = record["feature"], lane["role"]
    if args.verb == "done":
        return agent_done(root, record, lane, args)
    if args.verb == "stack":
        config = workspace_config(root)
        assert config is not None
        words = args.run[1:] if args.run[:1] == ["--"] else args.run
        if not words:
            raise TrackerError("stack needs a command: `stack -- <command> [args]`, or one quoted shell string")
        return queue_hold(root, config, namespace(queue="test", feature=feature, slot_class=None if "stack" not in config["slots"]["test"] else "stack",
                                                  run=words[0] if len(words) == 1 else words, timeout=STACK_WAIT))
    with project_lock(root):
        if args.verb == "bug":
            proof = {"ran": not (args.unproven or args.preexisting), "unproven": args.unproven, "preexisting": args.preexisting}
            return bug(root, namespace(feature=feature, action="add", title=args.title, severity=args.severity, spec_ref=args.spec_ref,
                                       environment=f"{role} on the spec checkout", reproduction=args.repro, expected=args.expected,
                                       actual=args.got, evidence=args.got, found_by=None, as_role=as_role(record, lane), **proof))
        if args.verb == "fixed":
            return bug(root, namespace(feature=feature, action="fixed", id=args.bug, fix=args.how, regression=args.test))
        if args.verb == "retest":
            if args.result == "ok":
                return bug(root, namespace(feature=feature, action="verify", id=args.bug, retest=args.evidence))
            return bug(root, namespace(feature=feature, action="reopen", id=args.bug, evidence=args.evidence))
        if args.verb == "tested":
            ids = [item["id"] for item in record["requirements"] if item["implemented"]] if args.req == "all" else [args.req]
            for rid in ids:
                result = requirement(root, namespace(feature=feature, action="tested", id=rid, evidence=args.evidence, evidence_from=None))
            return result
        if args.verb == "ask":
            return handoff(root, namespace(feature=feature, to="parent", question=args.text, as_role=as_role(record, lane)))
        if args.verb == "blocked":
            blocker(root, namespace(feature=feature, action="add", summary=args.text[:200], report=args.text))
            if verifying(record):
                return {"feature": feature, "blocker": "recorded", "next": "finish what you can, then `done`"}
            return handoff(root, namespace(feature=feature, to="parent", completed="blocked", remaining=args.text))
        if args.verb == "gap":
            reqs = args.req or [item["id"] for item in record["requirements"]]
            return tool_gap(root, namespace(feature=feature, action="add", capability=args.capability, requirement=reqs, why=args.why))
    raise TrackerError(f"unknown verb {args.verb}")


def build_agent_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="spec-tracker ASSIGN-...", description="an agent's commands; the assignment names the spec and your role")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("assignment")
    verbs = parser.add_subparsers(dest="verb", required=True)
    done = verbs.add_parser("done", help="your round is finished: records it and hands the spec on (writers: commit, fast CI, review)")
    done.add_argument("summary", help="what you did, in a sentence or two (reviewer: areas reviewed; tester: what you ran)")
    done.add_argument("--not-run", action="append", metavar="CHECK: WHY", help="a check that applies but could not run")
    done.add_argument("--passed", action="append", metavar="CHECK: EVIDENCE",
                      help="a check now run and passing (re-records one marked not_run earlier, under the same name)")
    found = verbs.add_parser("bug", help="file a bug you reproduced")
    found.add_argument("title")
    found.add_argument("--repro", required=True, help="the exact command or steps that show it")
    found.add_argument("--got", required=True, help="what it printed or did")
    found.add_argument("--expected", default="what the spec requires", help="what should happen (default: what the spec requires)")
    found.add_argument("--severity", choices=SEVERITIES, default="medium")
    found.add_argument("--spec-ref", default="spec", help="the requirement or spec section, e.g. R3")
    proof = found.add_mutually_exclusive_group()
    proof.add_argument("--unproven", action="store_true", help="found by reading, not reproduced (low/medium become follow-ups)")
    proof.add_argument("--preexisting", action="store_true", help="main already has it (a follow-up)")
    fixed = verbs.add_parser("fixed", help="fixer: a bug is fixed")
    fixed.add_argument("bug")
    fixed.add_argument("how")
    fixed.add_argument("--test", required=True, help="the regression test or check that fails without the fix")
    retest = verbs.add_parser("retest", help="tester: a fixed bug's retest")
    retest.add_argument("bug")
    retest.add_argument("result", choices=("ok", "fail"))
    retest.add_argument("evidence")
    tested = verbs.add_parser("tested", help="tester: a requirement (or all) observed working")
    tested.add_argument("req", help="REQ-n or all")
    tested.add_argument("evidence")
    for name, text in (("ask", "a question only the parent can answer (the spec and code don't)"), ("blocked", "the spec is contradictory or unsafe")):
        verbs.add_parser(name, help=text).add_argument("text")
    gap = verbs.add_parser("gap", help="a test capability the toolkit lacks")
    gap.add_argument("capability")
    gap.add_argument("why")
    gap.add_argument("--req", action="append", help="requirements it blocks (default: all)")
    stack = verbs.add_parser("stack", help="run a command that starts the shared test stack, holding a test slot")
    stack.add_argument("run", nargs=argparse.REMAINDER)
    return parser


def issued(root: Path, record: Record, role: str) -> bool:
    """A brief for the role went out recently and nobody has claimed it yet, or an agent holds it."""
    for lane in record.get("assignments", []):
        if lane["status"] == "active" and lane["role"] == role:
            if lanes.claimed(root, lane["id"]):
                return True
            stamp = supervise.parse(lane.get("issued_at"))
            if stamp and (supervise.datetime.now(supervise.timezone.utc) - stamp).total_seconds() < ISSUE_AGAIN:
                return True
    return False


AGENT_TYPES = {"planner": "spec-workflow:spec-planner", "implementer": "spec-workflow:spec-implementer", "fixer": "spec-workflow:spec-fixer",
               "reviewer": "spec-workflow:spec-reviewer", "tester": "spec-workflow:spec-tester", "toolsmith": "spec-workflow:spec-toolsmith"}


STACK_WAIT = "30m"
OWNER_ROLES = ("implementer", "fixer", "reviewer", "tester")
FEATURE_TOOLKIT = ("the spec whose branch makes this change: it stays the spec's own (other specs keep the shared tool) until the spec "
                   "is archived, then it joins implementation/toolkit.json")


def launch(root: Path, feature: str, role: str, why: str, fresh: bool = False, batch: int | None = None) -> Record:
    text = brief(root, namespace(feature=feature, role=role, batch=str(batch) if batch else None, final_batch=False, fresh=fresh, parent_confirmed=True))

    def mark(item: Record) -> None:
        lane = next((entry for entry in reversed(item.get("assignments", [])) if entry["status"] == "active" and entry["role"] == role), None)
        if lane:
            lane["issued_at"] = now()

    edit(root, feature, set(ROLES), mark)
    config = workspace_config(root)
    if config and config.get("owner") and role in OWNER_ROLES:
        text += "\n\nMode: owner"
    return {"do": "launch", "feature": feature, "role": role, "agent": AGENT_TYPES[role], "why": why, "brief": text}


def next_batch_number(root: Record, record: Record) -> int | None:
    plan = plans.latest(record, any_generation=True)
    if not plan:
        return None
    done_ids = {item["id"] for item in record["requirements"] if item["implemented"]}
    for item in plan["batches"]:
        if set(item["requirements"]) - done_ids and not deps.blocked_batch(record, item, root):
            return int(item["number"])
    return None


def advance(root: Path, config: Record, record: Record, actions: list[Record], writers: list[str]) -> None:
    """One record, as far as the tracker can take it; actions collects what needs the orchestrator."""
    feature, status, role = record["feature"], record["status"], record["current_role"]
    if record.get("main_conflict"):
        files = writer_conflicts(root, config, record) if role in ("implementer", "fixer") else []
        if files:
            branch, main = record["worktree"]["branch"], config["main"]
            merges = "; ".join(f"git -C {repo}/{branch} merge {main}" for repo in record["worktree"]["repos"])
            actions.append({"do": "tell", "feature": feature, "role": role, "files": files,
                            "message": f"main moved and now conflicts with your branch in {', '.join(files)}. Merge it now and resolve, "
                                       f"keeping both sides' intent: {merges}. Rerun your focused tests, then go on."})
        else:
            edit(root, feature, set(ROLES), lambda item: item.pop("main_conflict", None))
            record = load(root, feature)
    if pending_steps(record, root):
        actions.append({"do": "parent", "feature": feature, "why": "the spec changed", "commands": pending_steps(record, root)})
        return
    if status == "needs_answer":
        actions.append({"do": "answer", "feature": feature, "questions": [f"{item['id']} ({item['role']}): {item['text']}" for item in open_questions(record)],
                        "how": f"answer from the spec, plan, and code: `tracker answer {feature} --text \"...\"` (add --replan for a design question); "
                               "a product call goes to the user"})
        return
    if status == "blocked":
        actions.append({"do": "user", "feature": feature, "why": "specification blocker",
                        "blockers": [f"{item['id']}: {item['summary']}" for item in open_blockers(record)]})
        return
    if role == "parent" and not record["requirements"]:
        import_requirements(root, namespace(feature=feature, action="import", include_amended=False, exclude_amended=False))
        record = load(root, feature)
    implemented = any(item["implemented"] for item in record["requirements"])
    if role == "parent" and status in ("new", "awaiting_parent") and not implemented and not plans.latest(record) and plans.needs_plan(record) and not config.get("owner"):
        handoff(root, namespace(feature=feature, to="planner", completed="requirements imported", remaining="plan it"))
        actions.append(launch(root, feature, "planner", "plan the spec"))
        return
    if role == "planner":
        if not issued(root, record, "planner"):
            actions.append(launch(root, feature, "planner", "plan the spec"))
        return
    unimplemented = [item["id"] for item in record["requirements"] if not item["implemented"]]
    if role == "parent" and unimplemented and status not in ("bugs_found", "needs_tooling"):
        if len(writers) >= config.get("writers", WRITER_CAP):
            return
        if not record.get("worktree"):
            worktree(root, namespace(action="create", feature=feature, repos=None, base=None, parent_confirmed=True))
        handoff(root, namespace(feature=feature, to="implementer", completed="ready to build", remaining="executor batches",
                                parent_confirmed=True, reason="owner mode: the owner plans" if config.get("owner") else "small spec: no plan needed"))
        record, role = load(root, feature), "implementer"
    if role == "implementer":
        if any(item["status"] == "active" and item["role"] == "implementer" for item in record.get("assignments", [])):
            if not issued(root, record, "implementer"):
                actions.append(launch(root, feature, "implementer", "build the next batch"))
            return
        if not record.get("worktree"):
            worktree(root, namespace(action="create", feature=feature, repos=None, base=None, parent_confirmed=True))
            record = load(root, feature)
        number = next_batch_number(root, record)
        if plans.latest(record) and number is None:
            actions.append({"do": "wait", "feature": feature, "why": "the remaining batches require specs that aren't accepted yet"})
            return
        assign(root, namespace(feature=feature, role="implementer", from_plan=bool(plans.latest(record)), paths=None if plans.latest(record) else
                               [f"{repo}/**" for repo in record["worktree"]["repos"]], read_only=False, release=False, assignment=None, parallel=False,
                               batch=number, carve=None, carve_from=None, alongside=False, slot_class=None, parent_confirmed=True))
        writers.append(feature)
        actions.append(launch(root, feature, "implementer", f"build batch {number}" if number else "build the spec", batch=number))
        return
    if status == "bugs_found" or (role == "parent" and any(item["status"] == "open" for item in record["bugs"])):
        if len(writers) >= config.get("writers", WRITER_CAP):
            return
        for item in record["bugs"]:
            if item["status"] == "open":
                bug(root, namespace(feature=feature, action="assign", id=item["id"], fixer="fixer"))
        handoff(root, namespace(feature=feature, to="fixer", completed="bugs assigned", remaining="fix them"))
        assign(root, namespace(feature=feature, role="fixer", from_plan=bool(plans.latest(record, any_generation=True)),
                               paths=None if plans.latest(record, any_generation=True) else [f"{repo}/**" for repo in record["worktree"]["repos"]],
                               read_only=False, release=False, assignment=None, parallel=False, batch=None, carve=None, carve_from=None,
                               alongside=False, slot_class=None, parent_confirmed=True))
        writers.append(feature)
        actions.append(launch(root, feature, "fixer", f"fix {', '.join(item['id'] for item in load(root, feature)['bugs'] if item['status'] == 'assigned')}"))
        return
    if role == "fixer":
        if not issued(root, record, "fixer"):
            actions.append(launch(root, feature, "fixer", "fix the assigned bugs"))
        return
    if status == "needs_tooling" or role == "toolsmith":
        if role != "toolsmith":
            handoff(root, namespace(feature=feature, to="toolsmith", completed="tool gaps recorded", remaining="build the tools"))
            assign(root, namespace(feature=feature, role="toolsmith", from_plan=False, paths=[f"{repo}/**" for repo in record["worktree"]["repos"]],
                                   read_only=False, release=False, assignment=None, parallel=False, batch=None, carve=None, carve_from=None,
                                   alongside=False, slot_class=None, parent_confirmed=True))
        if not issued(root, load(root, feature), "toolsmith"):
            actions.append(launch(root, feature, "toolsmith", "build the missing test tools"))
        return
    state = queues.sync(root, config)
    for verifier, queue in (("reviewer", "review"), ("tester", "test")):
        if verifier not in (role, record.get("side_role")):
            continue
        item = queues.find(state, queue, feature)
        if item and item["state"] in queues.TAKEN and not issued(root, load(root, feature), verifier):
            has_lane = any(lane["status"] == "active" and lane["role"] == verifier for lane in load(root, feature).get("assignments", []))
            actions.append(launch(root, feature, verifier, "verify the patch" if verifying(record) else f"{queue} round", fresh=not has_lane))
        elif item and item["state"] == "waiting":
            actions.append({"do": "wait", "feature": feature, "why": f"waiting for a {queue} slot (#{queues.positions(state['queues'][queue]['items']).get(feature)})"})
    if status == "ready_for_acceptance" and role == "parent":
        if queues.find(state, "merge", feature) is None:
            queue_add(root, config, namespace(queue="merge", feature=feature, slot_class=None, priority=0, parent_confirmed=True))
        behind = train_wait(root, config, record) if config.get("merge_train") else None
        if behind:
            actions.append({"do": "wait", "feature": feature, "why": f"merge train: waits for {behind['behind']}, sent back for a conflict "
                                                                      f"in files this spec also changes ({', '.join(behind['files'][:3])})"})
            return
        actions.append({"do": "merge", "feature": feature, "command": "tracker merge", "why": "accepted: merge it (run as a background command)"})


def run_next(root: Path, args: argparse.Namespace) -> Record:
    config = workspace_config(root)
    assert config is not None
    actions: list[Record] = []
    with project_lock(root):
        for row in supervise.stuck(root)["stuck"]:
            record = load(root, row["feature"])
            if row["claimed"] and row["role"] in AGENT_TYPES:
                actions.append({**launch(root, row["feature"], row["role"], f"stuck: no progress for {row['idle_seconds'] // 60} min "
                                         f"(last: {row['last_signal']}); stop the old agent", fresh=True),
                                "retry": "a smaller scope after a context limit, another model after a tool error; after two retries replan"})
        records = load_all(root)
        writers = [item["feature"] for item in records if item["current_role"] in ("implementer", "fixer")]
        for record in records:
            if any(action["feature"] == record["feature"] for action in actions):
                continue
            advance(root, config, load(root, record["feature"]), actions, writers)
        known = {item["feature"] for item in load_all(root)}
        waves = subprocess.run([sys.executable, str(briefs.SPEC_CLI), "--json", "waves"], cwd=root, capture_output=True, text=True)
        startable = json.loads(waves.stdout).get("result", {}).get("startable", []) if waves.returncode == 0 else []
        for spec in startable:
            feature = spec["name"].removesuffix(".md")
            if feature in known or spec.get("kind") == "decision" or len(writers) >= config.get("writers", WRITER_CAP):
                if spec.get("kind") == "decision" and feature not in known:
                    actions.append({"do": "user", "feature": feature, "why": "a decision spec: archive it once the user accepts it"})
                continue
            initialize(root, namespace(spec=f"specs/{spec['name']}", title=None, early=False))
            advance(root, config, load(root, feature), actions, writers)
        for row in supervise.waiting(supervise.read(root)):
            actions.append({"do": "user", "feature": row.get("feature"), "why": row["decision"], "pick": row.get("pick"), "risk": row.get("risk"),
                            "answer": f"tracker decision resolve {row['id']} --answer \"<their words>\""})
        queues.sync(root, config)
    busy = [f"{item['feature']}: {item['current_role']}" for item in load_all(root) if item["current_role"] != "parent"]
    return {"actions": actions, "working": busy,
            "next": "do every action (launch agents in parallel, each with its brief verbatim), then run `tracker next` again when an agent "
                    "finishes or a background merge exits" if actions else "nothing to do now: wait for a running agent or merge to finish, then `tracker next`"}


def merge_command(root: Path, args: argparse.Namespace) -> Record:
    config = workspace_config(root)
    assert config is not None
    return merge_run(root, config, namespace(parent_confirmed=True))

HANDLERS: dict[str, Callable[[Path, argparse.Namespace], Any]] = {
    "init": initialize, "status": status, "list": status, "requirement": requirement, "file": changed_file,
    "check": check, "bug": bug, "blocker": blocker, "handoff": handoff, "gate": gate,
    "spec-check": spec_check, "spec-sync": spec_sync, "archive": archive, "restore": restore, "abandon": abandon, "overlap": overlap,
    "tool-gap": tool_gap, "toolkit": toolkit_command, "assign": assign, "claim": claim_assignment, "brief": brief,
    "plan": plan_command, "answer": answer, "join": join, "risk": set_risk, "follow-ups": follow_ups, "worktree": worktree,
    "pr": pr_command, "ci": ci_command, "queue": queue_command, "ui": ui_command,
    "stuck": lambda root, args: supervise.stuck(root, args.role), "capacity": capacity_command, "next": run_next, "merge": merge_command, "decision": supervise.decision,
}
# Long-running commands take the project lock per step, so CI runs and waits never block other agents' tracker calls.
LOCK_FREE = {"pr", "ci", "queue", "ui", "next", "merge"}
# Commands that move records between roles; the queues follow them.
SYNC_AFTER = {"init", "handoff", "answer", "assign", "claim", "join", "archive", "abandon", "restore", "brief"}


def sync_queues(root: Path) -> None:
    config = workspace_config(root, required=False)
    if config is not None:
        queues.sync(root, config)


def output(value: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps({"ok": True, "result": value}, separators=(",", ":")))
    elif value is None:
        return
    elif isinstance(value, str):
        print(value, end="")
    elif isinstance(value, list):
        for item in value:
            if "status" in item and "current_role" in item:
                early = f" [early, waiting on {', '.join(item['blocked_on_pending'])}]" if item.get("blocked_on_pending") else ""
                print(f"{item['feature']}: {item['status']} ({item['current_role']}){early}")
            else:
                print(" | ".join(f"{key}: {field}" for key, field in item.items()))
    elif "prs" in value:
        for item in value["prs"]:
            place = f", {item['queue']['name']} queue #{item['queue']['position']}" if item["queue"]["name"] else ""
            print(f"{item['feature']}: PR {item['state']}, {item['record_status']} ({item['current_role']}), fast CI {item['fast_ci']['result']}, "
                  f"rounds {item['review_rounds']}{place}" + (f"; BLOCKED: {'; '.join(item['blocking'])}" if item["blocking"] else ""))
    elif "queues" in value:
        for name, entry in value["queues"].items():
            holders = ", ".join(f"{item['feature']} [{item['class']}, {item['state']}]" for item in entry["holders"]) or "none"
            waiting = ", ".join(f"{item['position']}. {item['feature']} [{item['class']}]" + (" BLOCKED" if item.get("blocked") else "")
                                for item in entry["waiting"]) or "none"
            print(f"{name}: slots {entry['slots']}; holders: {holders}; waiting: {waiting}")
        for item in value["agents"]:
            print(f"agent {item['assignment']}: {item['role']} on {item['feature']} since {item['claimed_at']}")
    elif "lines" in value:
        print(f"tools: {value['tools']}; stale: {', '.join(value['stale']) or 'none'}")
        for line in value["lines"]:
            print(line)
    elif "status" in value and "current_role" in value:
        print(f"{value['feature']}: {value['status']} ({value['current_role']})")
        for key in ("blocked_on_pending", "plan_version", "plan_stale", "batches", "ownership", "superseded", "added", "changed", "retired",
                    "skipped", "warnings", "open_questions"):
            items = value.get(key)
            for item in items if isinstance(items, list) else [items] if items else []:
                print(f"{key}: {item}")
    else:
        for key, item in value.items():
            print(f"{key}: {item}")


def main() -> int:
    words = [word for word in sys.argv[1:] if word != "--json"]
    if words and words[0].startswith("ASSIGN-"):
        args = build_agent_parser().parse_args()
        try:
            output(agent_command(find_root(), args), args.json)
            return 0
        except (TrackerError, workspace.WorkspaceError) as error:
            if args.json:
                print(json.dumps({"ok": False, "error": {"code": "tracker_error", "message": str(error)}}, separators=(",", ":")))
            else:
                print(f"error: {error}", file=sys.stderr)
            return 1
    args = build_parser().parse_args()
    args.json = args.json or getattr(args, "json_after", False)
    try:
        root = find_root()
        if args.command in LOCK_FREE:
            output(HANDLERS[args.command](root, args), args.json)
            return 0
        with project_lock(root):
            value = HANDLERS[args.command](root, args)
            if args.command in SYNC_AFTER:
                sync_queues(root)
            output(value, args.json)
        return 0
    except (TrackerError, workspace.WorkspaceError) as error:
        if args.json:
            print(json.dumps({"ok": False, "error": {"code": "tracker_error", "message": str(error)}}, separators=(",", ":")))
        else:
            print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
