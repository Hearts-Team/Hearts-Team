---
name: hearts-diagnose
description: Diagnose a wrong, missing, intermittent or unsafe Hearts result. Use when a check fails, when the user asks how to classify or resolve failures, or before proposing a fix for a symptom.
---

# Find the first difference in one Hearts request

Use the [task setup](../hearts-task/SKILL.md#find-the-path-before-changing-it) and [checks before a run](../hearts-task/SKILL.md#check-one-execution) once, even on direct invocation. This Skill guides the developer, not Hearts. Diagnosis alone does not authorize a fix, device access, external writes or paid calls.

## Reconstruct the decision

1. Compare the expected outcome and forbidden effects with what the user saw. Name the source that can settle the difference. Keep a reported failure even if the next attempt succeeds.
2. Follow the actual entry point. Join [events](../../../docs/interfaces.md#agent-실행-이벤트) and [diagnostics](../../../docs/run-logging.md#실행-흐름-읽기) by `run_id`. Separate restored segments, parent and child calls, steps and attempts. Inspect the first attempt before recovery. Before a run exists, check the client and request handler separately. Time alone cannot join two records.
3. Find the first decision that went wrong. List the facts and actions that this decision needed, including conditions that change the answer, such as the year or unit. Trace each one. Compare what its producer returned with what the next consumer actually received. Follow it through the first choice, validation, execution, fresh observation and final report. Mark skipped stages separately from missing evidence. Check the next consumer even when a tool reports success.

## Classify Browser Use and Mobile Use failures

When asked how to group failures, identify this existing Hearts classification and apply it, even for advice alone. Use the user's analogy to explain the categories, not to replace them.

For each request, compare the actual screen, the device or worker output, the model input (including allowed actions and any Skill or Playbook), the choice, the execution result and the next observation. Check the final answer against **all** requested conditions. A `completed` status or a matching phrase alone does not prove success. Keep past examples separate from the reported run. Cite the case and success criterion for each count or omit the count.

Pick one primary cause at the **first difference that affected the outcome**. Note later problems separately.

| Cause | Evidence required |
| --- | --- |
| 도구 | An allowed action was necessary. Hearts could not express or execute it with the available tools. If a tool exists, check whether the model received it. A forbidden action is not a missing tool. |
| 관찰 | A necessary fact was visible on the screen but missing from the extracted data or the model input. Identify where it disappeared. |
| 업무 지식 | The model received all necessary facts and actions but misread a task condition or a service cue. Check which guidance reached that decision before changing its content. Missing guidance alone does not prove this cause. |
| 기타 또는 미확인 | Identify a different cause such as routing, permission, service limits, validation or termination. If evidence is missing or two causes still fit, mark the cause `미확인`. |

Finish each diagnosis with the category, the first observed difference and the evidence from that request. Separate what you could verify from whether Hearts met the goal.

- **Unknown:** State the missing evidence and one check that would distinguish the alternatives. Do not prescribe a fix yet.
- **Known:** Name one change to test and the result that would rule it out.

See [examples and comparison rules](../../../docs/agent-use-validation.md#실패했다면-무엇이-부족한가).

## Check only the boundaries on that path

| Symptom | Evidence that separates causes |
| --- | --- |
| A tool was not used | Check eligibility in [Run._tools and its caller](../../../app/runtime/runs.py). For public APIs, compare [search](../../../docs/public-api-catalog.md#실행), [approval after ranking](../../../app/integration/public_tools.py), the definitions sent on that turn, the model's first request and the executor. A catalog hit or a completed `public_select` proves neither delivery nor use. [Binding without a call](../../../tests/integration/test_public_tools.py) is possible. |
| A preference was ignored | Trace [Memory](../../../app/memory/conversation.py) from the right scope and active version through automatic inclusion or selection, refresh, Context and model input. Check [restoration](../../../app/runtime/runs.py) before inferring a missed selection. `memory_load` does not identify the items delivered. Use the [Memory experiments](../../../docs/memory-experiments.md#한-번-관측하고-필요한-부분만-재생한다) for synthetic comparisons. |
| The answer lost a fact | First check access, source freshness and what the tool could observe. Compare allowed fields, the tool result and answering model input. For [Browser Use or Mobile Use](../../../docs/agent-use-validation.md#같은-실행에서-대조할-근거), compare the worker or device with the inner model separately. Check filtering and truncation before adding advice. |
| The choice was wrong | Check the goal, available actions, constraints and applicable [Skill or Playbook](../hearts-task/SKILL.md#deliver-knowledge-only-where-hearts-reads-it) at the model that chose. Compare its first response with [Agent Loop](../../../app/runtime/graph.py) routing, validation and retries. Distinguish a rule, a correct refusal and a model choice. A bad answer alone does not identify a model defect. |
| An action failed or completion is uncertain | Separate rejection, dispatch, acknowledgement and [external verification](../../../docs/interfaces.md#외부-작업-재확인). For an approved write, follow the original `operation_id` through the [execution path](../../../app/runtime/graph.py) and the registered tool's `recover`, if available. Keep an inconclusive result open. Preserve approval and safety checks. Read back the original target within permission. Never repeat an uncertain write to find out if it worked. |

## Test the explanation

Name the earliest **observed** discrepancy and any earlier gaps. It is not necessarily the cause. If two explanations fit, identify one observation where their predictions differ.

- Zero calls: if the API definition reached the model, inspect its response. If it was absent, compare the approved candidates with the bound tools. To test this distinction offline, use `uv run --locked pytest -q tests/integration/test_public_tools.py -k 'binds_local_candidates or rechecks_approval'`. This does not recover a live request.
- Suspected missing knowledge: first check that the necessary facts and actions arrived. Compare the current behavior with only the proposed guidance changed. Check delivery in both conditions. Judge the outcome and forbidden effects, not a fixed sequence of actions.

Run the smallest permitted check. Hold the request and environment fixed. Change one factor at a time. If evidence is missing, isolate the boundary with synthetic data before proposing new logs. Follow the [privacy checklist](../../../docs/privacy.md#바꾸기-전에-확인할-것) before adding a probe. Record only what distinguishes the predictions, not raw messages, screens or model inputs. Remove temporary probes. If the distinction is still invisible, report it as unresolved.

For an authorized fix, show the same failure before and the outcome after. Check a changed example and an unrelated case for regressions. For intermittent failures, compare repeated attempts and report blocked runs separately. Follow [live verification](../hearts-task/SKILL.md#leave-a-reproducible-result). A replay can isolate a defect, not prove a live result.

Report the user outcome separately from the diagnosis: what failed or remains unverified, where the evidence first differs, which explanation the check supports or rules out, and the next decisive check if still open.
