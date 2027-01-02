---
name: pr
description: "Use when opening a PR or writing its body."
metadata:
  credits:
    skill: show-me
    author: Dex Horthy
    organisation: Humanlayer
    url: "https://github.com/humanlayer/skills/blob/main/plugins/show-me/skills/show-me/SKILL.md"
---

Before you open the PR, run `uv run --no-project python -m tools.pr_inbox`. A long session may have missed requests that came after it started. Handle them with `.agents/skills/pr-reply/SKILL.md`.

Use this template for writing the PR body:

```markdown
## Summary

<diagram, diff-sketch, or tree>

## For Teammates

- @<login> <what to decide or change>

## Evidence

- **Before:** <screenshot/output/failing test run>
  **After:** <screenshot/output/passing test run>

## Merge Danger

**Door:** <one-way or two-way>

<one-way only, if the team already agreed: 합의: when and what>

<optional: description>

**Blast Radius:** <one-word description>

<optional: potential ramifications of merge>
```

## Sections

Skip all preambles and keep prose brief. Use the team's terms from `README.md`.

### Summary

Pick the smallest view that makes the key point clear.

- Show logic or an algorithm as pseudocode:

```text
on(save)
  if content is unchanged
    return cached result
  write new content
  return fresh result
```

- Show runtime control flow as a call tree:

```text
submitForm
  createSession
    persistPrompt
    launchAgent
  navigateToSession
```

- Show UI structure as a component tree, including state and module boundaries that matter:

```text
<SessionPage> (apps/example/src/routes/session.tsx)
  useSessionEvents()
  <SessionToolbar>
    <RunSkillButton> (packages/ui)
```

- Show file responsibility or a broad refactor as a shallow file tree:

```text
src/
├── commands/       # parses user actions
├── sessions/       # owns session state
└── transport/      # sends API requests
```

- Show component interaction, control flow, or data flow with Mermaid:

```mermaid
sequenceDiagram
    participant User
    participant UI
    participant Daemon
    User->>UI: choose command
    UI->>Daemon: send expanded prompt
    Daemon-->>UI: stream result
```

- Use `diff` when the point is what changes and the surrounding shape already exists. Match the diff shape to the topic.

For a component change:

```diff
 <SessionPage>
   useSessionEvents()
   <SessionToolbar>
+    <RunSkillButton />
   <SessionTimeline>
+    <SkillResultCard />
```

For a file-layout change:

```diff
 src/
 ├── commands/
+│   └── show-me.ts       # expands the slash command
 ├── sessions/
-└── transport.ts
+└── transport/
+    ├── client.ts
+    └── stream.ts
```

For a call-tree or call-stack change:

```diff
 submitForm
   createSession
     persistPrompt
+    expandSkillMention
     launchAgent
-  navigateToSession
+  navigateToSession
+    subscribeToEvents
```

For a state or control-flow change:

```diff
 on(save)
-  write content
+  if content is unchanged
+    return cached result
+  write new content
+  invalidate cache
```

- Show the whole block when most of it is new, when omitted context would hide ownership or order, or when the user needs a copyable target shape:

```ts
function expandSkill(command: string): string {
  const skillName = command.slice(1);
  return `use the ${skillName} skill`;
}
```

#### Guidance

Place each visual next to the short text it supports. Keep only the calls, files, props, states, and boundaries needed to answer the user's current question or the options to resolve the current discussion point.

You may use one of these, you may use several, it is unlikely you will use all of them. Use your judgement and don't overwhelm the user.

### For Teammates

Name a teammate only when they have something to decide or change. Otherwise omit the section. Their agent shows them only the line with their name, so make that line stand alone. When the door is one-way, Slack also calls them with the PR number, once per person per PR. When it is two-way, Slack stays quiet.

Check the current task, open PRs, and affected callers. Mention the person who must decide or change something, not a past module owner. Verify each login against [TEAM](../../../tools/pr_body.py). If there is no action, omit the mention.

If the door is two-way, merge without waiting. If it is one-way, write the line as the question to decide. Nothing blocks the merge: the user decides when to merge. If the team already agreed, write the `합의:` line under the door so that the reader knows. Write that line only from what the user told you. Never infer an agreement.

A classifier also reads the diff of each commit. It never uses Slack and never blocks the merge. It leaves its verdict in the `One-way` commit status. After CI finishes, read it:

```bash
gh api "repos/{owner}/{repo}/commits/$(git rev-parse HEAD)/status" --jq '.statuses[] | select(.context == "One-way") | .description, .target_url'
```

If it says one-way or cannot tell, tell the user the reason and whether you agree. The user decides whether to change the door. The classifier can be wrong. No output means that it did not judge the commit: say so.

### Evidence

State the user's goal and forbidden effects. Compare the same case before and after. Give the relevant revisions, environment, command or safe steps, observed outcome, and limits. For a small edit, show the changed result and the focused check.

For live work, say where the teammate could watch the same run. Identify the final screen or source that confirmed the result. Separate actual service behavior from builds, test doubles, and Replay. Name missing observations and blockers. Link the regression case or procedure another agent can use without private logs. Omit private data, raw model input, and credentials. Share images only when safe.

Right after you open a PR to `dev`, run the read-only command in [매월 첫 PR의 증거 점검](../../../docs/development.md#매월-첫-pr의-증거-점검). If your PR is the first of the month, add that month's record to Evidence once. Use the existing CI results. Leave missing evidence inconclusive. This check does not block a merge.

### Merge Danger

A PR is a one-way door when it does any of these. Everything else is two-way.

- External transfer: the change adds a new external service that receives personal data by design, or adds a new kind of personal data to what an external service receives. Personal data that a user might happen to type into a search query does not count. A user's questions and conversations with the assistant are not search queries: treat them as personal data, even when the change uses them to search. Information that is already public does not count. Backups kept inside the team's own cloud account do not count. Code that runs only on a developer's own computer with test accounts or made-up data does not count. The change that makes a server or real users run it does.
- Data loss: because of the deployment, user data that is already stored is lost or becomes unusable, and a revert does not bring it back. Deletion that a user asks for, temporary data, test data, and deployment images do not count.

Judge what happens after the merge, not whether the commit can be reverted. Reverting the code does not bring back data that was already sent or deleted. CI fails when the body has no door.

When a PR to `dev` adds a file under `migrations/versions/`, apply it to the server database before the merge (`migrations/README.md`). Then add this line under the door: `**서버 DB:** <revision> 적용함`. Write it only after you saw the new version on the server. The `Door` check fails without it, because a merge without the migration stops every later deploy.

The blast radius is the potential impact or scope of the changes introduced by this PR. Consider all possibilities. Examples are layout shift, breakages for consumers, mobile responsiveness, etc.
