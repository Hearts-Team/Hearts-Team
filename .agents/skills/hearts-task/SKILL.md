---
name: hearts-task
description: Develop a Hearts capability, investigate behavior, verify an end-to-end request, or author knowledge for Hearts. Skip isolated edits that do not affect behavior.
---

# Follow one user outcome

This Skill is for the developer. Hearts does not read this directory. Resolve links from this file. Run commands at the server root.

## Find the path before changing it

1. State the observable result, the forbidden effects, and what would disprove success. Use the matching intent and acceptance criteria. For example, [existing orders](../../../docs/intent/real-e2e.md) and [their checks](../../../docs/spec/capability-map.md) do not authorize a new order or a cart change. Ask the Coordinator only for missing product decisions or permission. Proceed with safe work.
2. Check `git status -sb`, `git rev-parse HEAD`, and `gh pr list --base dev` in each affected checkout. Compare the deployed revision and configuration with the code you read. Check the [client](https://github.com/Hearts-Team/hearts-client/tree/dev) entry point for requests from a phone. Recheck open changes on resume. If a revision or service is unavailable, name the gap.
3. Read the [first integration example](../../../docs/architecture.md#첫-통합-예시) before choosing what to build or verify first. Trace the actual entry point to the final observation. For a new feature, find the closest working case and the first link it lacks. For an existing failure, keep the original request and environment as the control.

| Decision | Read only the matching sources |
| --- | --- |
| Product comparison, option prices, or shopping knowledge | [Shopping cases and delivery](shopping.md). Check the site, app, and operation before reusing an example. |
| Tool available to this request? | For chat, inspect `Run._tools` in [runs.py](../../../app/runtime/runs.py), including early returns, mode, and providers. Check what reached the model. For other entry points start at the caller, not the catalog. Compare [existing actions](../../../docs/reusable-actions.md) before adding a [ToolSpec](../../../docs/tool-framework.md). |
| Changed mail, preference, notification, approval, or uncertain write | Follow the [calendar example and checks](../../../docs/architecture.md#첫-통합-예시). A notification receipt is not a device observation. A lost reply is not permission to write again. |
| Did the request cross a boundary? | Compare [events and API](../../../docs/interfaces.md), [contracts](../../../app/contracts/), producers, consumers, [test doubles](../../../mocks/), and matching tests. Verify both apps for an API change. Agree on incompatible changes with the Coordinator first. |

Search by the user's term **and** the tool or field found at the caller. For example:

```sh
git grep -ilE '네이버|naver|site_guide' -- app tools tests docs examples
git log -5 --oneline -- app/interaction/computer_use/guides tests/interaction/computer_use/test_guides.py
```

## Locate the first difference

- For Mobile Use or Browser Use, follow [the shared checks](../../../docs/agent-use-validation.md) and the [device](../../../docs/mobile-use-v2.md) or [worker](../../../docs/browser-use-v2.md) procedure before the run. Tell the teammate where to watch that execution. Check build variant, endpoint, model, tool availability, and permissions. The [phone lab](../../../tools/phone_lab/README.md) in scripted mode checks wiring only.
- For any path, join [events](../../../docs/interfaces.md#agent-실행-이벤트) to [diagnostics](../../../docs/run-logging.md#실행-흐름-읽기) by execution, not time. Inspect the first attempt before retries. Separate restored segments and calls. For an offline example of events, run `uv run --locked python -m examples.trace`. The demo uses a fake model and calendar.
- Compare the source observation, input at the model boundary, first response, validation, command, and next observation. Distinguish rules from model decisions. If a boundary is invisible, name it and the last confirmed fact. A trace of stages cannot reconstruct missing model input. Use synthetic data to isolate that boundary. Do not log raw content.

| First difference | Correction to investigate |
| --- | --- |
| Source lacks the fact, or access failed | Check account, service, permission, freshness, and the observation tool. |
| Screen shows the price but model input omits it | Compare extraction, filtering, numbering, and truncation. More advice cannot restore the price. |
| Required action is absent or rejected | Check registration, capability, validation, and approval separately. Preserve a correct refusal. |
| Facts and actions arrived but the choice is wrong | Check the goal, instruction conflicts, knowledge selection, and model response. Test a changed example before generalizing. |
| Command succeeded but the result differs | Inspect the target, new observation, and final report. Recover uncertain writes by verification, not repetition. |

## Deliver knowledge only where Hearts reads it

Keep operations and safety checks in tools. For a runtime Skill, state the task, required facts, decision rule, and when to abstain. For a Playbook, scope an observed cue to a service, screen, and condition that makes it invalid. Find the loader and the actual consumer before editing. If neither exists, show the missing contract to the Coordinator instead of shipping an unread file. Check selection, absence on unrelated requests, another example, and another service when possible. Keep site-only evidence local to the site. Follow [how to maintain guidance](../../../docs/agent-use-validation.md#판단에-필요한-지식). For a Browser Use hint, compare no hint, the current hint, and the candidate with the [browser lab](../../../tools/browser_lab/README.md) before you register it.

## Leave a reproducible result

Run the smallest relevant check, then repeat the approved live path. Distinguish failure, success, and missing evidence for the environment and for Hearts. Report replacements and the final source of truth. For repeated failures across deployments, use [team metrics](../../../docs/team-metrics.md), not one run. Keep [local work records](../../../docs/work-log.md) private.

Put a reusable finding in the nearest regression test or task procedure. Link it from the relevant route if needed. Give the condition, safe reproduction, observed result, and what would invalidate it. Update or retire it when behavior changes. If another agent missed it, fix the trigger, stale source, observation, or code boundary that caused the miss. Do not keep a second history. Use [PR Evidence](../pr/SKILL.md#evidence) for the result and limits.
