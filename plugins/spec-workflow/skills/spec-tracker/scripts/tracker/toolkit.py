"""The project test toolkit manifest (implementation/toolkit.json): durable, project-owned test tools."""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path, PurePosixPath
from typing import Any

from . import workspace
from .store import TrackerError, write_atomic

SCHEMA_VERSION = 1
CAPABILITIES = (
    "be.inspect", "be.seed", "be.fault", "be.concurrency",
    "fe.drive", "fe.inspect", "fe.audit", "env.isolate", "data.cleanup", "test.runner",
)
MOCK = re.compile(r"^ext\.mock\.[a-z0-9][a-z0-9-]*$")
NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
MODES = ("read-only", "mutating")
FORBIDDEN_LOCATIONS = ("specs", "implementation")
SMOKE_TIMEOUT = 300
OUTPUT_TAIL = 400


def path(root: Path) -> Path:
    return root / "implementation" / "toolkit.json"


def load(root: Path) -> dict[str, Any]:
    file = path(root)
    if not file.is_file():
        return {"schema_version": SCHEMA_VERSION, "managed_by": "spec_tracker.py", "tools": []}
    try:
        value = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise TrackerError(f"cannot read implementation/toolkit.json: {error}") from error
    if not isinstance(value, dict) or value.get("schema_version") != SCHEMA_VERSION or not isinstance(value.get("tools"), list):
        raise TrackerError("unsupported or malformed implementation/toolkit.json")
    return value


def effective(root: Path, record: dict[str, Any] | None = None) -> dict[str, Any]:
    """The manifest a spec sees: the shared one, plus the tools its branch added, changed, or removed (`--feature`), with
    the smoke results it ran on its own checkouts. Other specs' unmerged tool edits never reach it."""
    manifest = load(root)
    if not record:
        return manifest
    tools = {tool["name"]: tool for tool in manifest["tools"]}
    for name, tool in (record.get("toolkit") or {}).get("changes", {}).items():
        if tool is None:
            tools.pop(name, None)
        else:
            tools[name] = dict(tool)
    for name, result in (record.get("toolkit") or {}).get("verified", {}).items():
        if name in tools and result["at"] >= tools[name].get("updated_at", ""):
            tools[name] = {**tools[name], "verified_at": result["at"], "verified_result": result["result"]}
    return {**manifest, "tools": sorted(tools.values(), key=lambda item: item["name"])}


def merge_changes(root: Path, record: dict[str, Any]) -> list[str]:
    """At archive: the spec's tool edits and smoke results become the shared manifest's."""
    overlay = record.get("toolkit") or {}
    if not overlay.get("changes") and not overlay.get("verified"):
        return []
    mine = {tool["name"]: tool for tool in effective(root, record)["tools"]}
    manifest = load(root)
    tools = {tool["name"]: tool for tool in manifest["tools"]}
    touched = sorted(set(overlay.get("changes", {})) | set(overlay.get("verified", {})))
    for name in touched:
        if name in mine:
            tools[name] = mine[name]
        else:
            tools.pop(name, None)
    manifest["tools"] = list(tools.values())
    save(root, manifest)
    return touched


def save(root: Path, manifest: dict[str, Any]) -> None:
    manifest["tools"].sort(key=lambda item: item["name"])
    path(root).parent.mkdir(parents=True, exist_ok=True)
    write_atomic(path(root), json.dumps(manifest, indent=2, sort_keys=True) + "\n")


def capability(value: str) -> str:
    if value in CAPABILITIES or MOCK.match(value):
        return value
    raise TrackerError(f"unknown capability {value!r}; use one of {', '.join(CAPABILITIES)}, or ext.mock.<service>")


def provides(tool: dict[str, Any], wanted: str) -> bool:
    """A tool provides `ext.mock` when it has any `ext.mock.<service>`; otherwise capabilities match exactly."""
    return any(item == wanted or item.startswith(wanted + ".") for item in tool["capabilities"])


def localize(root: Path, command: str, branch: str | None = None) -> str:
    """Worktree mode: `cd <repo>` runs in `<repo>/<branch>` (default `<repo>/main`)."""
    try:
        config = workspace.load(root)
    except workspace.WorkspaceError as error:
        raise TrackerError(str(error)) from error
    return workspace.rewrite(config, command, branch or config["main"], root) if config else command


def exists(root: Path, relative: PurePosixPath) -> bool:
    """In worktree mode a repo-relative location (`be/cmd/x`) exists when any checkout (`be/<branch>/cmd/x`) has it."""
    try:
        config = workspace.load(root)
    except workspace.WorkspaceError:
        config = None
    if (root / relative).exists():
        return True
    if config is None or len(relative.parts) < 2 or relative.parts[0] not in config["repos"] or not (root / relative.parts[0]).is_dir():
        return False
    rest = PurePosixPath(*relative.parts[1:])
    return any((checkout / rest).exists() for checkout in (root / relative.parts[0]).iterdir() if checkout.is_dir())


def location(root: Path, value: str) -> str:
    relative = PurePosixPath(value)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise TrackerError(f"location must be a relative path inside the project: {value}")
    if relative.parts[0] in FORBIDDEN_LOCATIONS:
        raise TrackerError(f"toolkit tools may not live under {relative.parts[0]}/")
    if not exists(root, relative):
        raise TrackerError(f"location does not exist yet; build the tool first: {value}")
    return relative.as_posix()


def find(manifest: dict[str, Any], name: str) -> dict[str, Any]:
    for tool in manifest["tools"]:
        if tool["name"] == name:
            return tool
    raise TrackerError(f"unknown toolkit tool: {name}")


def stale(tool: dict[str, Any]) -> bool:
    """Never verified, last smoke failed, or changed since the last passing smoke run."""
    return tool.get("verified_result") != "passed" or tool.get("verified_at", "") < tool.get("updated_at", "")


def view(tool: dict[str, Any]) -> dict[str, Any]:
    return {**tool, "stale": stale(tool)}


def listing(root: Path, wanted: str | None, record: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    tools = effective(root, record)["tools"]
    return [view(tool) for tool in tools if wanted is None or provides(tool, wanted)]


def apply(root: Path, tool: dict[str, Any], args: Any) -> None:
    if args.capability:
        tool["capabilities"] = sorted({capability(item) for item in args.capability})
    # --command is parsed as `entry`: argparse already uses `command` for the subcommand name.
    for field, attribute in (("command", "entry"), ("smoke", "smoke"), ("owner_spec", "owner_spec"), ("description", "description"), ("guard", "guard")):
        value = getattr(args, attribute, None)
        if value is not None:
            tool[field] = value
    if args.location is not None:
        tool["location"] = location(root, args.location)
    if args.mode is not None:
        tool["mode"] = args.mode
    if tool.get("mode") == "mutating" and not tool.get("guard"):
        raise TrackerError("a mutating tool needs --guard: how it refuses the dev database and shared data unless explicitly targeted")


def add(root: Path, args: Any, timestamp: str, record: dict[str, Any] | None = None) -> dict[str, Any]:
    """With `record`, the tool goes into that spec's toolkit changes (shared at archive), not the shared manifest."""
    if not NAME.match(args.name):
        raise TrackerError("tool name must be lowercase kebab-case")
    manifest = effective(root, record)
    if any(tool["name"] == args.name for tool in manifest["tools"]):
        raise TrackerError(f"toolkit tool already exists: {args.name}; use toolkit update")
    tool: dict[str, Any] = {"name": args.name, "added_at": timestamp, "updated_at": timestamp, "verified_at": "", "verified_result": ""}
    apply(root, tool, args)
    store(root, manifest, tool["name"], tool, record)
    return view(tool)


def update(root: Path, args: Any, timestamp: str, record: dict[str, Any] | None = None) -> dict[str, Any]:
    manifest = effective(root, record)
    tool = dict(find(manifest, args.name))
    apply(root, tool, args)
    tool["updated_at"] = timestamp
    store(root, manifest, tool["name"], tool, record)
    return view(tool)


def remove(root: Path, args: Any, record: dict[str, Any] | None = None) -> dict[str, Any]:
    manifest = effective(root, record)
    find(manifest, args.name)
    store(root, manifest, args.name, None, record)
    if record is None:
        shared = load(root)
        shared.setdefault("removed", []).append({"name": args.name, "reason": args.reason})
        save(root, shared)
    return {"name": args.name, "removed": True}


def store(root: Path, manifest: dict[str, Any], name: str, tool: dict[str, Any] | None, record: dict[str, Any] | None) -> None:
    if record is not None:
        overlay = record.setdefault("toolkit", {})
        overlay.setdefault("changes", {})[name] = tool
        overlay.setdefault("verified", {}).pop(name, None)
        return
    shared = load(root)
    shared["tools"] = [item for item in shared["tools"] if item["name"] != name] + ([tool] if tool else [])
    save(root, shared)


def verify(root: Path, names: list[str], timeout: int, timestamp: str, branch: str | None = None,
           record: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run smoke commands from the project root (worktree mode: in `<repo>/main`, or `branch`'s checkouts).
    Stores only the result, never the output (it may hold secrets). With `record`, the result is that spec's own."""
    manifest = effective(root, record)
    chosen = [find(manifest, name) for name in names] if names else list(manifest["tools"])
    results = []
    for tool in chosen:
        started = time.monotonic()
        try:
            process = subprocess.run(localize(root, tool["smoke"], branch), shell=True, cwd=root, capture_output=True, text=True, timeout=timeout)
            passed, output = process.returncode == 0, (process.stdout + process.stderr).strip()
        except subprocess.TimeoutExpired:
            passed, output = False, f"timed out after {timeout}s"
        result = "passed" if passed else "failed"
        if record is not None:
            record.setdefault("toolkit", {}).setdefault("verified", {})[tool["name"]] = {"at": timestamp, "result": result}
        else:
            tool.update(verified_at=timestamp, verified_result=result)
        entry = {"name": tool["name"], "passed": passed, "seconds": round(time.monotonic() - started, 1)}
        if not passed:
            entry["output_tail"] = output[-OUTPUT_TAIL:]
        results.append(entry)
    if record is None:
        save(root, manifest)
    failed = [item["name"] for item in results if not item["passed"]]
    return {"verified": len(results), "failed": failed, "results": results}


def summary(root: Path, branch: str | None = None, record: dict[str, Any] | None = None) -> dict[str, Any]:
    """One compact line per tool for delegation prompts (worktree mode: commands point at `branch`'s checkouts)."""
    tools = effective(root, record)["tools"]
    return {
        "tools": len(tools),
        "stale": sorted(tool["name"] for tool in tools if stale(tool)),
        "lines": [f"{tool['name']} [{', '.join(tool['capabilities'])}] {tool.get('mode', '?')}: {localize(root, tool['command'], branch)}" for tool in tools],
    }
