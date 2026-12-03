"""Owner mode: rounds.py compares pilot specs with the archive."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import test_flow
from test_prs import PrCase
from test_workflow import FEATURE, spec_text

ROUNDS = Path(__file__).resolve().parents[1] / "skills" / "spec-owner" / "scripts" / "rounds.py"


def record(feature: str, hours: int, roles: list[str], bugs: list[tuple[str, str]]) -> dict:
    return {
        "feature": feature, "created_at": "2026-11-01T00:00:00Z", "updated_at": f"2026-11-01T{hours:02d}:00:00Z",
        "assignments": [{"role": role} for role in roles],
        "bugs": [{"severity": severity, "status": status} for severity, status in bugs],
    }


class RoundsTest(unittest.TestCase):
    def test_pilot_against_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "implementation" / "archive"
            archive.mkdir(parents=True)
            records = {
                "0001-old": record("0001-old", 6, ["planner", "implementer", "tester", "fixer", "tester", "fixer", "tester"],
                                   [("low", "verified"), ("medium", "verified"), ("high", "verified")]),
                "0002-old": record("0002-old", 4, ["planner", "implementer", "tester", "fixer", "tester"], [("low", "verified")]),
                "0003-pilot": record("0003-pilot", 1, ["implementer", "reviewer", "tester"], [("low", "follow_up")]),
            }
            for name, value in records.items():
                (archive / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")
            (archive / "0000-untracked.json").write_text(json.dumps({"feature": "0000-untracked"}), encoding="utf-8")
            process = subprocess.run([sys.executable, str(ROUNDS), "--root", temporary, "--ids", "3,9", "--json"],
                                     text=True, capture_output=True, check=True)
            result = json.loads(process.stdout)
        self.assertEqual(result["pilot"], {"specs": 1, "wall_hours_median": 1.0, "wall_hours_p90": 1.0, "tester_rounds_median": 1,
                                           "fixer_rounds_median": 0, "bugs_mean": 1, "fixed_bugs_mean": 0, "low_share": 1.0})
        self.assertEqual(result["baseline"]["specs"], 2)
        self.assertEqual(result["baseline"]["wall_hours_median"], 5.0)
        self.assertEqual(result["baseline"]["wall_hours_p90"], 6.0)
        self.assertEqual(result["baseline"]["tester_rounds_median"], 2.5)
        self.assertEqual(result["baseline"]["fixed_bugs_mean"], 2)
        self.assertEqual(result["not_archived"], [9])


OWNER_BODY = "# Demo\n\n## Requirements\n\n" + "".join(f"- **R{n}** Behavior {n}.\n" for n in range(1, 5))


class OwnerFlowTest(PrCase):
    """The parent steps of skills/spec-owner/SKILL.md, run against the real tracker."""

    workspace, next, launched, agent = test_flow.FlowTest.workspace, test_flow.FlowTest.next, test_flow.FlowTest.launched, test_flow.FlowTest.agent

    def setUp(self) -> None:
        super().setUp()
        self.write_spec(f"{FEATURE}.md", spec_text(0, "demo", body=OWNER_BODY))

    def start_owner(self, *not_run: str) -> str:
        self.tracker("init", f"specs/{FEATURE}.md")
        self.tracker("requirement", "import", FEATURE, "--parent-confirmed")
        self.tracker("worktree", "create", FEATURE, "--parent-confirmed")
        self.tracker("handoff", FEATURE, "--to", "implementer", "--completed", "spec ready", "--remaining", "owner builds and proves it",
                     "--parent-confirmed", "--reason", "owner mode: the owner plans")
        actions = self.next()
        self.assertFalse([item for item in actions if item.get("role") == "planner"], actions)
        owner = self.launched(actions, "implementer")
        self.assertEqual(len(self.record()["requirements"]), 4)
        self.tracker("decision", "add", "--feature", FEATURE, "--phase", "build", "--decision", "one table", "--why", "order matters",
                     "--evidence", "internal/b.go", "--result", "kept")
        self.branch_file(FEATURE, "internal/b.go")
        self.agent(owner, "done", "built and proved R1-R4", *(word for check in not_run for word in ("--not-run", check)))
        self.assertEqual(self.record()["status"], "ready_for_verify")
        actions = self.next()
        return self.launched(actions, "reviewer") + " " + self.launched(actions, "tester")

    def test_next_creates_a_missing_worktree_for_a_handed_off_spec(self) -> None:
        self.tracker("init", f"specs/{FEATURE}.md")
        self.tracker("requirement", "import", FEATURE, "--parent-confirmed")
        self.tracker("handoff", FEATURE, "--to", "implementer", "--completed", "spec ready", "--remaining", "build",
                     "--parent-confirmed", "--reason", "owner mode")
        self.launched(self.next(), "implementer")
        self.assertEqual(self.record()["worktree"]["branch"], "spec-0000-demo")

    def test_a_low_bug_goes_to_follow_up_and_the_spec_merges(self) -> None:
        reviewer, tester = self.start_owner().split()
        self.agent(reviewer, "bug", "Typo in the error", "--repro", "go test ./internal", "--got", "erorr", "--severity", "low")
        self.agent(reviewer, "done", "reviewed internal/; slop: one long function")
        self.agent(tester, "tested", "all", "drove each live check")
        self.agent(tester, "done", "drove the API")
        self.tracker("bug", "follow-up", FEATURE, f"BUG-{FEATURE}-001", "--reason", "low: no user hits it", "--parent-confirmed")
        actions = self.next()
        self.assertFalse([item for item in actions if item.get("role") == "fixer"], actions)
        self.assertEqual(next(item for item in actions if item["do"] == "merge")["feature"], FEATURE)
        self.assertEqual(self.tracker("merge")["result"]["result"], "merged")
        self.assertEqual(self.tracker("follow-ups")["result"][0]["severity"], "low")

    def test_an_inconclusive_live_check_holds_the_gate(self) -> None:
        reviewer, tester = self.start_owner("R4 live check: no browser here").split()
        self.agent(reviewer, "done", "reviewed internal/")
        self.agent(tester, "tested", "all", "drove each live check")
        self.agent(tester, "done", "drove the API")
        error = self.tracker("gate", FEATURE, "acceptance", succeeds=False)["error"]["message"]
        self.assertIn("R4 live check", error)

    def test_a_user_facing_bug_gets_a_fresh_owner_and_a_full_round(self) -> None:
        reviewer, tester = self.start_owner().split()
        self.agent(tester, "bug", "Save loses data", "--repro", "curl -X POST /save", "--got", "500", "--severity", "high")
        self.agent(tester, "done", "drove the API")
        self.agent(reviewer, "done", "reviewed internal/")
        fixer = self.launched(self.next(), "fixer")
        self.branch_file(FEATURE, "internal/b_test.go")
        self.agent(fixer, "fixed", f"BUG-{FEATURE}-001", "saved atomically", "--test", "go test ./internal")
        self.assertTrue(self.agent(fixer, "done", "fixed the save")["result"]["verify"].startswith("full"))  # light is for low bugs only
        actions = self.next()
        rereviewer, retester = self.launched(actions, "reviewer"), self.launched(actions, "tester")
        self.agent(rereviewer, "done", "reviewed the fix")
        self.agent(retester, "retest", f"BUG-{FEATURE}-001", "ok", "save returns 200")
        self.agent(retester, "tested", "all", "observed again")
        self.agent(retester, "done", "retested")
        self.assertEqual(self.record()["status"], "ready_for_acceptance")

    def test_a_tester_records_a_check_it_could_not_run_before_as_passed(self) -> None:
        reviewer, tester = self.start_owner().split()
        self.agent(reviewer, "done", "reviewed internal/")
        self.agent(tester, "tested", "all", "drove each live check")
        self.agent(tester, "done", "drove the API", "--not-run", "full suites: stack was down")
        self.assertIn("full suites", self.tracker("gate", FEATURE, "acceptance", succeeds=False)["error"]["message"])
        self.tracker("handoff", FEATURE, "--to", "tester", "--completed", "stack back", "--remaining", "run the full suites", "--parent-confirmed")
        self.tracker("assign", FEATURE, "--role", "tester", "--read-only", "--parent-confirmed")
        again = re.search(r"Assignment: (ASSIGN-\S+)", self.tracker("brief", FEATURE, "--role", "tester")["result"]).group(1)
        self.agent(again, "done", "ran the full suites", "--passed", "full suites: npm run test:all exit 0, 17/17")
        self.assertEqual([(item["result"], item["role"]) for item in self.record()["checks"] if item["name"] == "full suites"],
                         [("not_run", "tester"), ("passed", "tester")])
        self.tracker("gate", FEATURE, "acceptance")

    def test_a_writer_records_a_check_a_tester_could_not_run(self) -> None:
        reviewer, tester = self.start_owner().split()
        self.agent(tester, "bug", "Save loses data", "--repro", "curl -X POST /save", "--got", "500", "--severity", "high")
        self.agent(tester, "done", "drove the API", "--not-run", "R4 live check: no browser here")
        self.agent(reviewer, "done", "reviewed internal/")
        self.launched(self.next(), "fixer")
        self.tracker("check", "add", FEATURE, "--name", "R4 live check", "--method", "fe-drive", "--result", "passed",
                     "--evidence", "drove R4 in the browser: saved")
        self.assertEqual([(item["result"], item["role"]) for item in self.record()["checks"] if item["name"] == "R4 live check"],
                         [("not_run", "tester"), ("passed", "fixer")])


class OwnerFlagTest(OwnerFlowTest):
    """workspace.json "owner": true: `next` starts every spec the owner way and marks every brief."""

    workspace = {**test_flow.FlowTest.workspace, "owner": True}

    def test_next_starts_the_owner_without_a_planner_and_marks_every_brief(self) -> None:
        actions = self.next()
        self.assertFalse([item for item in actions if item.get("role") == "planner"], actions)
        owner = self.launched(actions, "implementer")
        self.assertTrue(next(item for item in actions if item.get("role") == "implementer")["brief"].endswith("Mode: owner"))
        self.assertEqual(len(self.record()["requirements"]), 4)
        self.branch_file(FEATURE, "internal/b.go")
        self.agent(owner, "done", "built and proved R1-R4")
        actions = self.next()
        for role in ("reviewer", "tester"):
            self.launched(actions, role)
            self.assertTrue(next(item for item in actions if item.get("role") == role)["brief"].endswith("Mode: owner"))


if __name__ == "__main__":
    unittest.main()
