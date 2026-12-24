# Hearts 개발 안내

- 담당 영역은 README.md, 디렉터리 경계는 docs/architecture.md를 확인한다.
- 공통 데이터 모델은 app/contracts/에 있다. 호출 인터페이스와 테스트 대역의 구현 여부는 코드에서 확인한다.
- 공통 규격을 바꾸면 사용하는 모듈과 테스트 대역, docs/interfaces.md를 함께 확인한다.
- 개발은 dev에서 분기한다. PR을 올릴 때는 .agents/skills/pr/SKILL.md를 따른다.
- 변경한 동작을 확인하는 최소 테스트를 실행하고 결과를 기록한다. 실행 방법은 docs/development.md에 있다.
- 테스트 데이터에는 실제 이메일, 대화, OAuth 토큰을 넣지 않는다.

## 문서

- 새 문서는 docs/에 두고 README.md에 링크한다. 한 디렉터리에만 필요한 설명은 그 디렉터리의 README.md에 둔다.
- 같은 내용은 한 문서에만 적고 다른 곳에서는 링크한다.
- 동작, 설정, 공통 규격을 바꾼 PR에서 관련 문서도 함께 고친다. 개인정보의 저장, 외부 전송, 삭제, 비밀값 처리를 바꾸면 docs/privacy.md를 고친다.

## 다른 담당자와 맞추기

- 새 작업을 시작할 때 아래 명령으로 나에게 온 확인 요청을 찾는다. 나온 PR이 있으면 사용자에게 먼저 알리고 .agents/skills/pr-reply/SKILL.md를 따른다.
  `gh pr list --state all --search "mentions:@me -commenter:@me -author:@me" --json number,title,url`
- 다른 담당자의 모듈을 고쳐도 된다. 그 담당자가 알아야 할 변화는 PR 본문에 `@이름`과 함께 적는다.
- 열린 PR과 겹치면 나중에 머지하는 쪽이 먼저 들어간 동작을 유지하며 맞춘다.
- 머지하기 전에 내 PR의 리뷰 댓글을 .agents/skills/pr-reply/SKILL.md에 따라 처리한다.
