# 공통 규격 설계 범위

현재는 각 파일의 책임만 정했습니다. 필드, 타입, 함수 시그니처와 검증 코드는 다음 단계에서 정의합니다.

| app/contracts 파일 | 담을 내용 | 연동 대상 |
| --- | --- | --- |
| task.py | 사용자 요청 또는 선제 제안에서 시작하는 업무와 제약 | interaction, proactivity → runtime |
| event.py | 원본 변경 사건과 출처 | integration → memory, proactivity |
| action.py | 실행할 개별 도구 호출과 대상 | runtime → interaction, memory, integration |
| context.py | 범위에 맞는 기억과 근거 | memory → interaction, proactivity, runtime |
| approval.py | 승인 대상과 유효 범위, 처리 상태 | interaction ↔ runtime |
| result.py | 도구 호출 결과와 업무 전체의 상태 | integration, runtime, interaction |
| interfaces.py | 각 모듈이 다른 모듈에 제공할 메서드 | 전체 |

먼저 사용자와 비서, 연결 계정의 식별 범위를 정합니다. 다음으로 같은 업무와 같은 외부 변경을 구별할 식별자, 승인 후 변경된 요청의 처리 방식, 결과가 불확실할 때의 상태를 합의합니다.
