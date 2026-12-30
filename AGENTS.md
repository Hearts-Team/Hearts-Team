---
scope: Hearts server development and verification
authority: Project workflow. Use code and observed results for current behavior.
decided: 2026-12-31
---

# Hearts 개발 안내

- 담당 영역은 README.md, 디렉터리 경계는 docs/architecture.md를 확인한다.
- 공통 데이터 모델은 app/contracts/에 있다. 호출 인터페이스와 테스트 대역의 구현 여부는 코드에서 확인한다.
- 공통 규격을 바꾸면 사용하는 모듈과 테스트 대역, docs/interfaces.md를 함께 확인한다.
- 개발은 dev에서 분기한다. PR을 올릴 때는 .agents/skills/pr/SKILL.md를 따른다.
- 변경한 동작을 확인하는 최소 테스트를 실행하고 결과를 기록한다. 실행 방법은 docs/development.md에 있다.
- 테스트 데이터에는 실제 이메일, 대화, OAuth 토큰을 넣지 않는다.

## Hearts autonomy and verification

- Hearts observes the environment, chooses the next action, acts, and checks the result. Keep safety checks. Do not script the expected route or act in place of Hearts to pass a test.
- For Mobile Use and Browser Use, give the model general operating rules, then a relevant task or domain Skill, then a detailed playbook for the current app or site. Keep the user's goal and corrections separate. Guidance cannot grant permission, supply evidence, or decide completion.
- Change the narrowest layer that explains a failure. Verify the model input and the next observation. Report action success and task success separately. See [how to maintain guidance](docs/agent-use-validation.md#판단에-필요한-지식).
- Within the approved scope, the development agent runs the actual service path, watches the same live execution, and makes it visible to the user. Diagnose failures, fix the cause, and repeat the check. Do not ask the user to run routine retries or relay results.
- Logs, fixtures, and Replay help diagnose faults. They do not prove live behavior. If you cannot observe the real execution, report the unverified step and the blocker. Pass these rules to subagents.
- Before verifying Mobile Use or Browser Use, read [the shared criteria](docs/agent-use-validation.md) and the relevant [device](docs/mobile-use-v2.md) or [worker](docs/browser-use-v2.md) procedure.

## 문서

- 새 문서는 docs/에 두고 README.md에 링크한다. 한 디렉터리에만 필요한 설명은 그 디렉터리의 README.md에 둔다.
- 같은 내용은 한 문서에만 적고 다른 곳에서는 링크한다.
- 동작, 설정, 공통 규격을 바꾼 PR에서 관련 문서도 함께 고친다. 개인정보의 저장, 외부 전송, 삭제, 비밀값 처리, 도구, 기억을 바꾸기 전에 docs/privacy.md의 "바꾸기 전에 확인할 것"을 읽고, 바꾼 PR에서 이 문서를 함께 고친다.

## 다른 담당자와 맞추기

- 세션을 시작하거나 대화가 압축되면 hook이 나에게 온 미처리 PR 요청을 보여준다. 요청이 있으면 .agents/skills/pr-reply/SKILL.md를 따른다. hook이 실행되지 않았으면 아래 명령으로 직접 찾는다.
  `uv run --no-project python -m tools.pr_inbox`
- 다른 담당자의 모듈을 고쳐도 된다. 그 담당자가 알아야 할 변화는 PR 본문에 `@이름`과 함께 적는다.
- 열린 PR과 겹치면 나중에 머지하는 쪽이 먼저 들어간 동작을 유지하며 맞춘다.
- 머지하기 전에 내 PR의 리뷰 댓글을 .agents/skills/pr-reply/SKILL.md에 따라 처리한다.
