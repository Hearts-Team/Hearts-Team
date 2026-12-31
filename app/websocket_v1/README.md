# hearts.v1 메시지 검증

앱과 서버가 주고받는 WebSocket 텍스트 한 건을 연결 없이 검사한다. 현재는 개발용 규격이다. HTTP·SSE 경로와 앱은 그대로 동작한다.

## 앱 연동에 쓰는 파일

| 자료 | 적용 대상 |
|---|---|
| [앱 발신 스키마](../../examples/websocket-v1/app.schema.json) | 앱이 서버로 보내는 메시지 12종. 구독, 명령, 화면 반영 확인 등 |
| [서버 발신 스키마](../../examples/websocket-v1/server.schema.json) | 앱이 서버에서 받는 메시지 20종. 접수 응답, 사건, 동기화 등 |
| [메시지 예시 63개](../../examples/websocket-v1/websocket-v1.examples.json) | 501건의 메시지와 시나리오 설명 142건을 포함한 합성 자료 |

예시에서 `cases[].steps[].from`으로 발신자를 고른 뒤 **`message` 객체만** 해당 JSON Schema(Draft 2020-12)로 검사한다. `from`이 `scenario`이면 설명을 읽고 다음 단계로 넘어간다. `precondition`은 시작 조건이며 `expected`는 해당 흐름에서 기대하는 업무 결과다. 둘 다 전송하지 않는다.

예를 들어 첫 사례의 `subscribe`에는 앱 발신 스키마를, 뒤따르는 `sync`에는 서버 발신 스키마를 쓴다. 구독의 `run_id`와 `after.run_id` 일치 여부처럼 필드 간 제약은 Python 검증기에서 추가로 확인한다.

## 사용법

서버 저장소 루트에서 실행한다. `app`과 `server`는 **보낸 쪽**이다.

```sh
printf '%s\n' '{"type":"subscribe","run_id":"10000000-0000-4000-8000-000000000001","sub_id":"s1"}' |
  uv run --locked python -m app.websocket_v1 check app

uv run --locked python -m app.websocket_v1 examples < examples/websocket-v1/websocket-v1.examples.json
```

`check`는 성공하면 종류만 출력한다. 잘못된 입력은 종료 코드 1과 오류 분류를 반환한다. 본문과 식별자를 오류 메시지에 복사하지 않는다.

`examples`는 `hearts.v1`의 각 메시지를 왕복 변환하고 명령 응답의 ID와 대상이 같은 사례 안에서 앞서 보낸 명령 또는 조회와 일치하는지 확인한다. 성공하면 `{"cases": 63, "messages": 501, "types": 32}`를 출력한다. 의도적인 응답 유실과 설명에서 생략한 중간 사건이 있을 수 있다. 시나리오의 업무 결과나 순번 연속성은 판정하지 않는다.

```python
from app.websocket_v1 import encode_message, validate_message

text = '{"type":"draining","retry_after_ms":5000}'
notice = validate_message(text, sender="server")
assert notice.retry_after_ms == 5000
wire = encode_message(notice, sender="server")
```

## 스키마 갱신

Python 메시지 모델을 변경하면 아래 명령으로 두 파일을 다시 생성한다. [회귀 검사](../../tests/test_websocket_v1.py)는 저장된 파일과 생성 결과가 다르거나 예시의 발신 방향·메시지 종류·건수가 달라지면 실패한다.

```sh
uv run --locked python -m app.websocket_v1 schema app > examples/websocket-v1/app.schema.json
uv run --locked python -m app.websocket_v1 schema server > examples/websocket-v1/server.schema.json
uv run --locked pytest -q tests/test_websocket_v1.py -k published
```

## 검증 범위

| 영역 | 확인하는 내용 |
|---|---|
| [연결과 구독](messages.py) | UTF-8 JSON 객체 한 건, 중복 키와 비유한 수 거부, 발신 방향, 연결·구독·화면 범위, 명령 조회와 응답 |
| [명령](commands.py) | `action`별 필수 입력, 답변의 선택·직접 입력 구분, 승인과 수정 분리, 대화 단위 음성 해제 |
| [공개 사건과 화면](events.py) | `kind`별 공개 데이터, 대기 대상, 종료와 표시 가능 여부, 화면 반영 위치 |
| [음성과 브라우저](media.py) | 대상과 세대, 기한 조합, 관찰 버전, 제어용 미디어 참조. 직접 조작 예시는 형식만 지원한다. |

처음 구독할 때는 `after`를 생략한다. 이어받을 때는 `after`에 같은 실행의 `run_id`, 기존 공개 범위의 `view_id`, 마지막으로 반영한 `seq`를 보낸다. 공개 사건은 1부터 시작하고 최초 화면 위치는 0일 수 있다. SSE 번호, 내부 사건·작업 순번, 추적 번호를 공개 위치로 변환하지 않는다. `ack`는 접수 결과이며 `applied`는 화면 반영 위치다. 둘 다 업무 완료를 뜻하지 않는다.

`unknown_outcome`과 `conflict`에는 원래 `command_id`와 `retryable: false`가 필요하다. 음성·화면의 `media_ref`는 개발용 예시에서 영문·숫자와 `-`, `_`, `~`, `.`으로 구성된 식별자로 제한한다. 첫 글자에 `.`을 쓸 수 없으며 URL이나 데이터 URI를 받지 않는다.

허용된 발신 형식은 예시와 현재 제어 규격 기준이다. 공개용 `view`와 `data`에 내부 실행 기록 전체를 넣지 않는다. 새 기능 이름을 읽는 것만으로 기능이나 조작을 허용하지 않는다. 가입자 권한, 기능 협상 결과, 명령 영수증과 중복 처리, 기한의 실제 유효성, 재생 가능 범위와 저장·복구는 연결 및 Runtime 연동 시 별도로 확인해야 한다.
