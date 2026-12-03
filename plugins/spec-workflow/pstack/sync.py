#!/usr/bin/env python3
"""Keep the pstack fork in step with upstream.

The files listed in pstack.json are copies of upstream pstack files, edited where ldgstack's process needs it.
`commit` is the upstream version our copies are based on. One edit is applied to every upstream file on the way in,
so it never shows up as ours or conflicts: skills other than the principles lose `disable-model-invocation`, because
ldgstack agents load them with the Skill tool.

    sync.py status          which files we edited, and which ones upstream changed since `commit`
    sync.py diff [FILE...]  our edits against the upstream file at `commit`
    sync.py update [REF]    three-way merge upstream REF (default: main) into our copies, then pin REF's commit
    sync.py import FILE...  copy new upstream files at `commit` and add them to pstack.json
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent
MANIFEST = Path(__file__).resolve().parent / "pstack.json"
CACHE = Path.home() / ".cache" / "ldgstack" / "pstack-upstream"


def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(CACHE), *args], capture_output=True, text=True, check=check)


def fetch(repo: str) -> None:
    if not (CACHE / ".git").exists():
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", "--filter=blob:none", "--no-checkout", repo, str(CACHE)], check=True)
    git("fetch", "-q", "origin")


def upstream(manifest: dict, ref: str, file: str) -> str | None:
    result = git("show", f"{ref}:{manifest['path']}/{file}", check=False)
    if result.returncode != 0:
        return None
    if file.startswith("skills/principle-"):
        return result.stdout
    return result.stdout.replace("\ndisable-model-invocation: true\n", "\n", 1)


def local(file: str) -> str | None:
    path = PLUGIN / file
    return path.read_text(encoding="utf-8") if path.exists() else None


def status(manifest: dict) -> None:
    latest = git("rev-parse", "origin/main").stdout.strip()
    print(f"pinned {manifest['commit'][:9]}, upstream main {latest[:9]}")
    for file in manifest["files"]:
        base = upstream(manifest, manifest["commit"], file)
        edited = "edited" if local(file) != base else ""
        moved = "upstream changed" if upstream(manifest, latest, file) != base else ""
        if edited or moved:
            print(f"  {file:60} {edited:7} {moved}")


def diff(manifest: dict, files: list[str]) -> None:
    for file in files or manifest["files"]:
        with tempfile.NamedTemporaryFile("w", suffix=".md") as base:
            base.write(upstream(manifest, manifest["commit"], file) or "")
            base.flush()
            subprocess.run(["diff", "-u", "--label", f"upstream/{file}", "--label", file, base.name, str(PLUGIN / file)])


def update(manifest: dict, ref: str) -> None:
    target = git("rev-parse", f"origin/{ref}" if git("rev-parse", "-q", "--verify", f"origin/{ref}", check=False).returncode == 0 else ref).stdout.strip()
    conflicts = []
    for file in manifest["files"]:
        base, theirs, ours = upstream(manifest, manifest["commit"], file), upstream(manifest, target, file), local(file)
        if theirs is None:
            print(f"  {file}: deleted upstream, kept ours")
            continue
        if theirs == base:
            continue
        with tempfile.TemporaryDirectory() as scratch:
            paths = {name: Path(scratch, name) for name in ("ours", "base", "theirs")}
            for name, text in (("ours", ours or ""), ("base", base or ""), ("theirs", theirs)):
                paths[name].write_text(text, encoding="utf-8")
            result = subprocess.run(["git", "merge-file", "-L", "ldgstack", "-L", "base", "-L", "upstream",
                                     *map(str, paths.values())], capture_output=True, text=True)
            (PLUGIN / file).parent.mkdir(parents=True, exist_ok=True)
            (PLUGIN / file).write_text(paths["ours"].read_text(encoding="utf-8"), encoding="utf-8")
        print(f"  {file}: {'CONFLICT' if result.returncode else 'merged'}")
        if result.returncode:
            conflicts.append(file)
    manifest["commit"] = target
    MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"pinned {target[:9]}" + (f"; resolve the conflict markers in {len(conflicts)} file(s)" if conflicts else ""))


def import_files(manifest: dict, files: list[str]) -> None:
    for file in files:
        text = upstream(manifest, manifest["commit"], file)
        if text is None:
            sys.exit(f"{file} does not exist upstream at {manifest['commit'][:9]}")
        (PLUGIN / file).parent.mkdir(parents=True, exist_ok=True)
        (PLUGIN / file).write_text(text, encoding="utf-8")
        if file not in manifest["files"]:
            manifest["files"].append(file)
    manifest["files"].sort()
    MANIFEST.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    command, *args = sys.argv[1:] or ["status"]
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    fetch(manifest["repo"])
    if command == "status":
        status(manifest)
    elif command == "diff":
        diff(manifest, args)
    elif command == "update":
        update(manifest, args[0] if args else "main")
    elif command == "import":
        import_files(manifest, args)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
