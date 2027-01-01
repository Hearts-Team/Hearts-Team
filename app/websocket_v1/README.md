# hearts.v1 메시지 검증

앱과 서버가 주고받는 WebSocket 텍스트 한 건을 연결 없이 검사한다. [Playground 7b](../../docs/interfaces.md#playground에서-실시간-수신-고르기)는 실행 구독, 양방향 명령과 상세 수신을 지원한다. [Android 7b](../../docs/interfaces.md#android-일반-채팅의-7b-수신)는 지정 사용자에 한해 `/api/runs/ws`에서 구독만 지원한다. 나머지 메시지는 개발용 예시다.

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

## 서버 공통 송수신

[MessageTransport](transport.py)는 한 연결에서 `receive()`, `send(message)`, `close()`를 제공한다. 연결을 수락한 쪽에서 인증을 마친 FastAPI 또는 Starlette 소켓마다 `WebSocketTransport(socket)` 하나를 생성한다. 이후 같은 소켓의 입출력은 이 객체를 통해서만 처리한다. [Playground 연결](playground.py)은 `/runs/ws`에서 `hearts.v1` 하위 프로토콜만 수락한다.

- 첫 메시지 `hello`의 기능은 `playground.timeline`이다. 10초 안에 `subscribe` 하나를 받고 새 `view_id`와 `through=0`인 현재 상태를 준다. 이전 위치가 있어도 새 화면부터 시작한다.
- 알림은 해당 실행의 `agent`, `clarification`, `approval`, `result` 중 하나다. 한 화면에 아직 반영하지 않은 알림이 64개면 발송을 멈춘다. 30초 안에 반영 순번이 진전하지 않으면 연결을 닫는다. `unsubscribe`도 구독만 종료한다. 기본 구독에서는 명령과 미디어를 받지 않는다.
- 연결 한도는 소유자별 8개, 프로세스 전체 128개다. 수신 텍스트는 메시지당 UTF-8 4 KiB, 양방향 협상과 구독이 끝난 뒤에는 수정 입력을 위해 512 KiB까지 처리한다. 이 한도는 ASGI가 조립한 메시지에 적용된다.

### 양방향을 선택한 연결

1. `hello.feature_negotiation`이 참이면 `client.features`의 `features`에 양방향은 `["playground.commands"]`, 상세 수신은 `["playground.commands", "playground.details"]`를 보낸다. `features.accepted`에서 받은 `features_id`로 같은 연결에서 구독한다. 협상과 구독을 합쳐 10초까지 기다린다.
2. 동기화 후 `command`로 `answer`, `decision`, `cancel`만 받는다. [웹 명령 처리](control.py)에서 목표 버전과 대기 ID를 확인한다. `approve`, `approve_with_edits`, `reject`를 구분한다. 단순 수정, 목표 변경, 비용 대기 해제, 음성과 브라우저 조작은 지원하지 않는다.
3. `command.status`는 같은 소유자·실행의 원래 `command_id`만 조회한다. 같은 ID의 처리는 직렬화하고 판정이 불명확하면 재개하지 않는다. DB를 쓰면 처리 전 ID 선점과 처리 후 결과 기록 사이에 서버가 중단돼도 미확정으로 남긴다. [보관과 삭제](../../docs/privacy.md#실행-이어보기)를 따른다. 서버 기동 중 한 실행에서 명령 ID 128건까지 대조하고 취소 한 자리를 추가로 둔다.

### 상세 수신

- 선택한 웹 연결에만 `sync`와 각 `event`에 `timeline`을 함께 보낸다. `view`는 같은 시점의 [RunView](../runtime/runs.py), `events`는 이번 구독에서 아직 보내지 않은 공개 AgentEvent 목록이다. `sync`에서는 기존 추적 전체를 보낸다. 구독별로 목록 위치를 관리하고 화면을 반영한 클라이언트는 `applied`를 보낸다. 첫 화면은 순번 0이다.
- `ack`는 접수 응답이다. 진행 중인 실행은 그 뒤 새 화면을 보내며, 결과 본문은 종료 상태의 `timeline.view`에서 읽는다. 첫 구독 시 이미 종료된 실행도 `sync`로 결과를 받는다.
- 기능 협상에 실패하거나 상세 본문이 누락되거나 전송 한도를 넘겨 소켓이 닫히면 웹은 같은 실행의 SSE를 이어 본다. 초기 실행과 명령을 자동으로 다시 보내지 않는다. Android 구독은 이 기능을 협상할 수 없다.

### 전송 계층 사용 예시

```python
from app.websocket_v1.transport import WebSocketTransport


async def serve(socket, handle):
    transport = WebSocketTransport(socket)
    try:
        request = await transport.receive()
        reply = await handle(request)
        if reply is not None:
            await transport.send(reply)
    finally:
        await transport.close()
```

위 예시는 메시지 한 건을 처리하고 종료한다. 실제 연결에서는 수신 루프와 송신을 분리한다. `handle`은 연동할 업무 처리부를 뜻한다. 명령의 접수 여부는 Runtime이 저장을 확인한 뒤 결정한다.

- **수신**은 앱의 JSON 텍스트 한 건을 읽어 앱 메시지 모델을 반환한다. 같은 연결에서 두 번째 수신을 동시에 시도하면 `RuntimeError`가 발생한다. 수신만으로 접수 응답을 보내지 않는다.
- **송신**은 서버 메시지 모델만 받는다. 검증 후 고정한 텍스트를 요청 순서대로 한 번씩 쓴다. 선택 인자 `before_write`는 앞선 쓰기가 끝난 뒤 잠금 안에서 실행한다. 이 검사에서 예외가 발생하거나 `write_timeout`을 넘으면 해당 메시지는 쓰지 않는다. 검사 중에는 같은 소켓으로 송신하지 않는다. 쓰기 완료는 앱의 수신이나 화면 반영을 보장하지 않는다. 대기 중인 송신을 취소하면 해당 건만 빠진다.
- **형식 오류**는 `InvalidMessage`로 알린다. 원문을 돌려보내거나 자동 종료하지 않는다. 상대 단절, 입출력 실패, 종료 후 사용은 `TransportClosed`로 알린다. 전달 여부가 불분명한 메시지는 재전송하지 않는다.
- **연결 종료**는 진행 중인 입출력의 취소를 요청하고 대기 중인 송신을 막는다. 진행 중인 입출력을 호출자가 취소해도 연결을 종료하며 호출자에게 취소가 전달된다. 정리할 때 `close()`를 호출하면 여러 호출자가 같은 종료 결과를 기다린다. 기존 쓰기 중단과 종료 프레임 전송이 `write_timeout` 안에 끝나지 않으면 `TransportClosed("close_failed")`를 알린다. 이때 하위 소켓의 실제 종료는 보장할 수 없다. 재연결은 새 객체를 사용한다.

기본 시험값은 연결별 쓰기 중·대기 중인 UTF-8 텍스트 합계 1 MiB(`max_pending_bytes`), 하위 소켓 쓰기 한 건당 10초(`write_timeout`)다. 초과하면 해당 연결을 종료한다. 구독별 권한·순번·기한 확인과 전송 우선순위는 이 모듈에서 결정하지 않는다. [송수신 테스트](../../tests/test_websocket_v1_transport.py)는 Starlette WebSocket에 메모리 기반 ASGI 입출력을 연결해 실행한다.

## 공통 Runtime의 재구독

[복구 모듈](recovery.py)은 [공개 위치 저장소](../../docs/interfaces.md#큐-사건과-화면-순서)의 실행 하나를 대상으로 한다. 현재 Playground와 Android의 구독에는 등록하지 않았다. [7a 턴](../runtime/queued_turn.py) 하나의 큐 ID와 대화 전체의 실행 ID는 다르다. 기존 연결은 계속 현재 화면부터 받는다.

1. 인증한 연결에서 서버가 정한 `Views`와 `Scope`, 검증한 `Subscribe`를 사용한다. `after.view_id`는 이 경로에서 발급한 소문자 UUID이고 `after.seq`는 해당 화면에서 연속 반영한 마지막 번호다. 커서가 잘못됐거나 같은 화면의 미래 위치라면 거부한다.
2. `recover`는 누락된 `event`와 마지막 `sync`를 한 묶음으로 준비한다. `supports`는 DB 거래 중 연결에서 합의한 메시지인지 동기식으로 검사한다. `max_bytes`는 마지막 동기화를 포함한 재생 묶음의 UTF-8 크기 한도이고 `deadline`은 단조 시계 기준이다. Runtime이 재생 여부를 판단할 때 이미 기한이 지났거나 다른 조건을 충족하지 못하면 새로 허용한 `snapshot` 한 건만 준비한다. 이 한 건에도 전송 계층의 한도가 적용된다. 재생을 선택한 다음에는 첫 송신 전이라도 기한이 지나면 `TimeoutError`로 중단하고 자동으로 재구독하지 않는다.
3. `send_recovery`는 매 메시지 직전에 호출자가 제공한 `allowed(sync)`로 현재 세션, 화면의 공개 범위와 대기 참조 권한을 다시 확인한다. 현재 질문이나 승인 ID와 만료 시각은 마지막 화면에만 포함한다. 종료 본문은 제공하지 않는다. 재생 도중 만료·철회·송신 실패가 발생하면 그 자리에서 중단한다. 수신자는 마지막 `sync`를 받기 전에는 위치를 갱신하지 않는다.

[메시지 검사](../../tests/test_websocket_v1_recovery.py)와 [DB 연동 검사](../../tests/runtime/queue/test_websocket_recovery.py)에서 복구 순서와 공개 범위를 확인한다.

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
