---
name: why
description: "Use for 'why does X work this way', 'why we picked Y', design rationale, regressions, postmortems, or data-backed thresholds. Returns a cited read on decisions and tradeoffs. Use how for runtime behavior."
---

# Why

Answer from the record, not the code: read the commits and PR discussions that introduced the target and each later change, and other sources if the trail is thin. Cite what the authors wrote, mark your own inferences as inferences, and say what the record does not answer.

## In a spec run

Search the spec record first: `spec show <id> --effective`, `spec log <id>`, and `spec graph` for the requirements, amendments, and decision specs, then the tracker records under `implementation/` (bugs, blockers, user decisions, `tracker decision list`). An accepted-risk item or a decision spec is often the why.
