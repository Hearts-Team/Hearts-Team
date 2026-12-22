# Hearts

오늘을 함께 살아가고, 내일을 먼저 준비하는 당신만의 비서.

## Roles & Responsibilities

| 담당자 | 담당 영역 | 주요 책임 |
| --- | --- | --- |
| 안도현 | Interaction & Computer Use | 대화, 멀티모달 입력, 사용자 의도 파악, 업무 위임과 승인, UX, 브라우저와 기기 조작, 실행 환경 격리 |
| 윤진훈 | Integration & Verification | 인증, 외부 서비스 연동, 이벤트 관찰, 데이터 동기화, 원본 재조회와 결과 검증 |
| 조진근 | Memory & Consistency | 기억 추출과 저장, 검색, Context Engineering, 개인화, 기억 생명주기, 데이터 정합성 |
| 유종건 | Proactivity & Orchestration | 상황 인식, 선제적 판단, 개입 시점, 알림, 반복 업무, 작업 배분, 확장성 |
| 김현광 | Agent Runtime & Recovery | 업무 계획, Agent Loop, 도구 선택, 실행 상태 관리, 장기 실행, 장애 복구, 실행 추적 |

## 개발 시작

현재 구현된 API는 `GET /health`입니다. 모듈별 파일에는 각 파일이 맡을 역할을 기록했습니다.
API 키나 데이터베이스 없이 서버를 실행할 수 있습니다.

```bash
git switch dev
docker compose up --build api
```

다른 터미널에서 `curl http://127.0.0.1:8000/health`를 실행하면 `{"status":"ok"}`가 반환됩니다.
서버를 종료한 뒤에는 `docker compose down`으로 정리합니다.

- [담당 영역과 디렉터리](docs/architecture.md)
- [공통 데이터와 인터페이스 설계 범위](docs/interfaces.md)
- [Python 개발 환경, 테스트, 브랜치 사용법](docs/development.md)
