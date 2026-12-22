# 데이터베이스 변경 이력

저장소 루트에서 `uv sync --locked` 후 실행한다. 마이그레이션은 운영자 전용이며
웹 서버가 시작될 때 자동으로 실행하지 않는다.

- 직접 연결할 때는 관리자용 `MIGRATION_DATABASE_URL`을 작업 셸에만 설정하고
  `uv run alembic upgrade head`, `uv run alembic check`를 실행한다.
- 공용 서버의 첫 설치에서는 [개발자 API 설정](../docs/developer-api.md)에 따라
  SQL을 로컬에서 생성한 다음 SSM에서 적용할 수 있다.
- 새 리비전은 `uv run alembic revision -m "변경 내용"`으로 만든다.
  `--autogenerate`를 쓸 때는 env.py에 모든 관리 대상 테이블을 포함하고 생성된 SQL을 검토한다.

`0001_developer_keys`를 다운그레이드하면 키 등록 정보가 삭제된다.
일시 중지할 때는 개발자 키 DB 연결 설정을 비우고 API만 재배포한다.
