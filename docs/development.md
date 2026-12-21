# 개발 시작하기

## 브랜치

저장소를 복제한 뒤 최신 dev에서 담당 작업을 시작합니다. 예시는 실행 엔진 작업입니다.

```bash
git clone https://github.com/benjohnbill/Hearts-Team.git
cd Hearts-Team
git switch dev
git pull --ff-only
git switch -c feature/runtime
```

각 담당자는 `feature/interaction`, `feature/integration`, `feature/memory`, `feature/proactivity`, `feature/runtime` 중 자기 영역에 맞는 이름을 사용합니다. 작업 브랜치에서 dev로 PR을 열고 통합한 뒤 dev에서 main으로 반영합니다.

## Python으로 실행

Python 3.12 이상과 uv를 사용합니다. CI에서는 Python 3.13으로 검사합니다.

```bash
uv sync --locked
uv run uvicorn app.main:app --reload
```

[API 문서](http://127.0.0.1:8000/docs)에서 상태 확인 요청을 실행할 수 있습니다.
Docker 방식은 [README](../README.md)를 참고하세요. 두 방식 모두 기본 포트는 8000입니다.

## 테스트

```bash
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest -q
```

의존성을 추가할 때는 `uv add`를 사용하고 `pyproject.toml`과 `uv.lock`을 함께 반영합니다.

`dev`와 `main`에 병합하려면 `check`와 `Gitleaks`가 모두 통과해야 합니다.
`Gitleaks`는 PR의 각 커밋을 검사하므로 마지막 커밋에서만 키를 삭제해도 검사는 실패합니다.
실제 키를 올렸다면 즉시 폐기하고 재발급한 뒤 PR의 커밋 이력에서도 제거합니다.

## 선택 사항인 PostgreSQL

현재 상태 확인 API에는 DB가 필요하지 않습니다. 로컬 DB가 필요한 경우에만 다음 절차로 시작합니다.

1. .env 파일이 없으면 .env.example을 .env로 복사하고 POSTGRES_PASSWORD에 로컬 전용 비밀번호를 입력합니다.
2. `docker compose --profile db up -d db`로 PostgreSQL을 실행합니다.
3. `docker compose --profile db ps`로 상태를 확인합니다. 기본 주소는 127.0.0.1:5433, 사용자와 DB 이름은 모두 agent입니다.
4. `docker compose --profile db down`으로 종료합니다. 데이터는 볼륨에 남습니다.

.env 파일과 실계정 인증 정보는 Git에 추가하지 않습니다.
