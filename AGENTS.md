---
scope: Development in Hearts-Team. These instructions do not run inside Hearts.
authority: The user coordinates the work. Code and active registrations determine current behavior.
decided: 2026-12-31
---

# Develop Hearts

- Start with the user's outcome and forbidden effects. Follow the task across modules, services, and [clients](https://github.com/Hearts-Team/hearts-client/tree/dev). Module boundaries do not assign people.
- Before planning a feature, investigating behavior, verifying E2E, or writing a Skill or Playbook for Hearts, read [hearts-task](.agents/skills/hearts-task/SKILL.md). Inspect existing capabilities and evidence first. For a small unrelated edit, use the nearest check only.
- Hearts must observe, choose, act, and check the result. Keep validation, permissions, and approvals. Never script the expected route or act in place of Hearts.
- Within approval, run the actual service path, watch the same execution with the teammate, correct the cause, and retry. Do not ask the teammate to run routine retries or relay results. Logs, fixtures, and Replay cannot prove live behavior. Report missing observations and blockers.
- On delegation or resume, pass on or recover the goal, forbidden effects, permissions, relevant paths, revisions, evidence, and next unverified step. Give workers this file and the applicable procedure. Check their results yourself. Do not inherit approval from another task.

## Change and review

- Branch from `dev`. Run the [smallest relevant checks](docs/development.md#테스트). Use synthetic data. Keep private traces, accounts, credentials, and raw model input out of git and PRs.
- For a shared change, check [contracts](app/contracts/), callers, test doubles, and [interfaces](docs/interfaces.md). Update the affected documents with behavior, settings, or contracts. Keep one source per fact. Link new `docs/` pages from README.md. Use a local README for one directory.
- Before changing personal data storage, transfer, deletion, secrets, tools, or memory, read [the privacy checklist](docs/privacy.md#바꾸기-전에-확인할-것). Update that document in the same PR.
- At session start, resume, or compaction, check the [PR inbox hook](docs/development.md#브랜치). If it did not run, use `uv run --no-project python -m tools.pr_inbox` at the root. Handle requests and pre-merge review comments with [pr-reply](.agents/skills/pr-reply/SKILL.md).
- Use [pr](.agents/skills/pr/SKILL.md) for PRs. Ask only teammates who must act. If PRs overlap, the later merge must preserve the earlier behavior.
