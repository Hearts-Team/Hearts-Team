"""버전 2 예약 표시를 지원하는 앱이 보는 OpenAPI 예시. 가상 자료만 쓴다."""

from .checks import booking_objective

BOOKING_HEADER = "X-Hearts-Booking-View"
BOOKING_HEADERS = {
    BOOKING_HEADER: {
        "description": "제안 확인이 활성화되고 버전 2로 응답할 때만 포함합니다.",
        "schema": {"type": "string", "enum": ["2"]},
    }
}
BOOKING_VERSION = (
    "예약 조건을 표시할 수 있으면 매 요청에 2를 한 번만 보냅니다. "
    "생략·중복·다른 값은 기존 형식으로 처리합니다. 성공 응답의 같은 헤더를 확인하세요."
)

_APPROVAL = "00000000-0000-4000-8000-000000000006"
_OPTIONS = ("inquire_only", "confirm_within_limits")
PENDING_EXAMPLE = [
    {
        "approval": {
            "run_id": "00000000-0000-4000-8000-000000000005",
            "approval_id": _APPROVAL,
            "expires_at": "2030-04-08T10:30:00+09:00",
            "destination": "가상치과 ***",
            "objective": booking_objective(_OPTIONS, reschedule=True, duration=30, calendar=True),
            "allowed_windows": [
                {"start": "2030-04-12T09:00:00+09:00", "end": "2030-04-12T12:00:00+09:00"}
            ],
            "disclosure_fields": ["name"],
            "calendar_effect": "update",
        },
        "allowed_options": _OPTIONS,
        "reason": "initial",
        "duration_minutes": 30,
        "dial_before": "2030-04-08T10:31:00+09:00",
        "confirm_before": "2030-04-08T10:35:00+09:00",
        "calendar_before": "2030-04-08T10:40:00+09:00",
        "view_version": 2,
    }
]

DECISION_EXAMPLES = {
    "ordinary": {
        "summary": "일반 도구 승인",
        "value": {"approval_id": _APPROVAL, "approve": True},
    },
    "inquire_only": {
        "summary": "가능한 시간만 문의",
        "value": {"approval_id": _APPROVAL, "approve": True, "option_id": "inquire_only"},
    },
    "confirm_within_limits": {
        "summary": "표시한 범위 안에서 확정",
        "value": {
            "approval_id": _APPROVAL,
            "approve": True,
            "option_id": "confirm_within_limits",
        },
    },
    "reject": {
        "summary": "거절",
        "value": {"approval_id": _APPROVAL, "approve": False},
    },
}

DECISION_RESPONSE = """결정을 저장했습니다. 결과는 같은 실행을 다시 조회하세요.

버전 2에서 확정을 승인한 직후의 `booking_state` 예시

```json
{
  "view_version": 3,
  "current": null,
  "latest_decision": {
    "approval_id": "00000000-0000-4000-8000-000000000006",
    "approve": true,
    "option_id": "confirm_within_limits"
  }
}
```"""

STATUS_RESPONSE = """버전 2에서는 `booking_state.current`의 선택지만 표시합니다.
같은 실행에서 더 큰 `view_version`을 우선하고 종료 후에는 `result_version`도 확인하세요.

예약을 옮겼지만 일정 반영에 실패한 경우의 `status`는 `partial_failed`입니다.
다음은 이때의 `booking_result` 예시입니다.

```json
{
  "outcome": "CONFIRMED",
  "confirmed_start": "2030-04-12T11:00:00+09:00",
  "confirmed_end": "2030-04-12T11:30:00+09:00",
  "alternatives": [],
  "calendar": "failed",
  "summary": "예약을 4월 12일 금요일 오전 11시로 옮겼어요. 캘린더에 반영하지 못했어요."
}
```"""
