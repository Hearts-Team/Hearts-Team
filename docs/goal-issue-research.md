# Memory 실험을 독립적으로 수행할 수 있는 이슈로 나누는 방법

2026-12-25 조사 메모. 팀 규칙이 아니다. [실험 설계](memory-experiments.md)와 [이슈 초안](memory-milestones.md)을 검토할 때 참고한다.

## 목표를 맡기고 사람이 개입한 사례

- [Gareth Paul Jones의 Codex 사용기](https://garethpaul.com/writing/trying-codex-goal): 터미널에 웹 화면을 넣는 동작을 질문으로 먼저 좁히고 그 계획을 `/goal`에 넘겼다. 완료 보고 후 의심스러운 점을 물어 불필요한 파일 제거와 실제 생성 결과 검사를 추가로 요청했다. 완료 보고와 인수 판단은 달랐다.
- [Claire Vo의 설명](https://www.lennysnewsletter.com/p/the-codex-feature-that-works-while): Codex `/goal`로 Linear에 쌓인 작업을 정리했다. 기존 작업 분류 사례이지 새 로드맵 작성 사례가 아니다.
- [Copybook의 공개 실험](https://copybook.page/t/overnight-goal-for-open-issues-and-todos): 로컬 이슈 두 건과 TODO에 대해 각각 조사, 계획, 자율 수정, 결정 직전, 병합 준비 중 어디까지 가능한지 정하고, 막힌 항목은 남겨 둔 채 다음 일로 넘어가게 했다. 작은 실험으로, 일반적인 성공률을 뜻하지 않는다.
- [omp의 설명](https://github.com/can1357/oh-my-pi/issues/8188)과 [사용자 기록](https://github.com/can1357/oh-my-pi/issues/22019): `/guided-goal`은 목표, 검증, 범위, 시도 상한과 중단 조건을 대화로 정한 뒤 같은 목표 모드를 시작한다. 목표 합의와 실제 실행 시작은 구분해야 한다. 이번 조사에서 이 명령으로 Memory 이슈 전체를 발행한 기록은 확인하지 못했다.
- [OpenAI Symphony](https://openai.com/index/open-source-codex-orchestration-symphony/)는 계획에 동의한 뒤 이슈와 선행 관계를 생성한다. [GitHub Next의 작성 지침](https://github.com/githubnext/goal/blob/main/new-goal.md)은 새 에이전트가 첫 작업과 완료 여부를 알아낼 수 있는지 묻는다. 둘 다 omp 명령의 사용 기록은 아니다.

## 이슈의 검증과 실험의 검증을 분리한다

이슈를 넘기기 전에는 대화 이력을 모르는 에이전트가 이슈 하나와 기준 코드만 보고 첫 변경 위치, 입력과 기대 출력, 실패해야 할 사례, 검증 절차를 적게 한다. 선행 작업이 있다면 아직 존재하지 않는 결과와 그 형식까지 이슈에 명시한다. 그다음 이슈 사이의 입출력이 서로 맞는지 별도로 대조한다. [SWE-bench 검수 사례](https://openai.com/index/introducing-swe-bench-verified/)처럼, 정상적인 다른 구현이 이슈에 없던 조건으로 탈락하지 않는지도 확인한다.

[Stripe의 CI](https://stripe.dev/blog/minions-stripes-one-shot-end-to-end-coding-agents-part-2)와 [OpenAI의 문서 수정 실습](https://developers.openai.com/cookbook/examples/codex/build_iterative_repair_loops_with_codex)은 서로 다른 반복 상한을 쓴다. 이슈 작성에 최적인 횟수를 입증한 사례는 아니다. [교차 검토 연구](https://arxiv.org/abs/2607.21656)에서도 코드 검토 모델의 조합에 따라 개선과 악화가 모두 관찰됐다. 모델의 동의보다 근거와 반례를 남긴다.

## Memory 실험 설계에 반영할 근거

- [ChatGPT의 Memory 설계](https://openai.com/index/chatgpt-memory-dreaming/)는 대화 중 기억 저장과 대화 밖에서 여러 기록을 다시 정리하는 작업을 구분한다. 이전 정보의 활용, 선호 준수, 시간이 지난 뒤의 정확성을 각각 평가한다. Hearts에서는 배경 작업이 늦어져도 정정과 삭제가 즉시 우선하는지 시험한다.
- [LongMemEval](https://arxiv.org/abs/2410.10813)은 저장한 기록을 검색할 수 있게 만드는 단계, 검색 단계, 읽고 답하는 단계를 나눈다. [MemDerive](https://arxiv.org/abs/2610.25373)는 사건을 먼저 정의하고 규칙으로 중간 상태와 정답을 계산한 뒤 자연어 기록을 만든다. MC-04의 정답은 제품 검색 결과로 만들지 않는다.
- [MERIT](https://arxiv.org/abs/2609.05441)는 도구 실행 뒤 외부 상태로 채점하고, 같은 근거의 순서만 바꿔 오래된 값의 영향을 분리한다. MC-05에서는 정답 근거가 없었던 경우와 정답이 있었지만 잘못 행동한 경우를 다른 실패로 기록한다.
- [MemDelta](https://arxiv.org/abs/2606.29914)는 임베딩 모델만 바꿔도 방법 간 우열이 바뀔 수 있음을 보였다. [palace-rs 개발자](https://dev.to/icegaming/i-spent-a-week-with-claude-code-trying-to-squeeze-more-out-of-my-memory-tools-longmemeval-score-20h3)는 개발용과 시험용 질문을 분리하고 실제 용도에 해당하는 별도 검사도 수행했다. 일주일간 비교한 변경은 채택하지 않았다. Claude Code를 사용했지만 `/goal` 사용 여부는 명시하지 않았다.

실험의 종료 조건은 후보의 채택이 아니라, 같은 입력으로 기준과 후보를 비교하고 채택·기각·판단 보류의 근거를 남기는 것이다. 제품의 합격 기준은 [Memory 요구사항](memory-requirements.md)을 따른다.
