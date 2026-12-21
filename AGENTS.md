# Hearts 개발 안내

- 담당 영역은 README.md, 디렉터리 경계는 docs/architecture.md를 확인한다.
- 공통 데이터 모델은 app/contracts/에 있다. 호출 인터페이스와 테스트 대역의 구현 여부는 코드에서 확인한다.
- 공통 규격을 바꾸면 사용하는 모듈과 테스트 대역, docs/interfaces.md를 함께 확인한다.
- 개발은 dev에서 분기한다. PR 본문을 작성할 때는 .agents/skills/pr/SKILL.md를 따른다.
- 변경한 동작을 확인하는 최소 테스트를 실행하고 결과를 기록한다. 실행 방법은 docs/development.md에 있다.
- 테스트 데이터에는 실제 이메일, 대화, OAuth 토큰을 넣지 않는다.
