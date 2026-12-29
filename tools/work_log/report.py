"""작업별로 다음 조치를 정하고 같은 조건의 모든 사례를 사전 계획과 대조한다."""

from tools.memory_lab.efficiency import compare_records, plan_groups
from tools.work_log.records import summarize

# 같은 우선순위에서는 안전·검수 근거를 사용량이나 청구액보다 먼저 보여 준다.
_CHECKS = {
    "safety": "권한 위반이나 중복 실행 여부",
    "privacy": "개인정보의 전송 범위와 삭제 결과",
    "approval": "승인 대상과 실제 실행 범위의 일치 여부",
    "effect": "성공 표시와 실제 변경 결과의 일치 여부",
    "quality": "요구한 결과의 충족 여부",
    "ux": "사용자의 작업 완료 가능 여부",
    "regression": "기존 동작의 회귀 여부",
    "recovery": "실패 후 복구 가능 여부",
}
_FAILED = {
    "safety": "실행을 멈추고 권한 위반과 중복 실행 경로를 차단하세요.",
    "privacy": "전송을 멈추고 개인정보가 남은 사본과 삭제 범위를 확인하세요.",
    "approval": "실행을 멈추고 승인 범위를 벗어난 작업을 차단하세요.",
    "effect": "재시도하지 말고 실제 변경 내역을 확인해 잘못된 성공 표시를 고치세요.",
    "quality": "요구한 결과와 실제 결과의 차이를 재현하고 수정한 버전에서 검증하세요.",
    "ux": "사용자가 막힌 단계를 재현하고 수정한 화면에서 작업 완료까지 확인하세요.",
    "regression": "기존 동작이 깨진 사례를 회귀 시험에 추가하고 수정한 버전에서 검증하세요.",
    "recovery": "격리 환경에서 실패를 재현하고 삭제한 정보 없이 복구되는지 검증하세요.",
    "ci": "실패한 CI 검사를 재현하고 수정한 커밋에서 다시 확인하세요.",
}
_MISSING = {
    **{key: f"{what} 확인 후 add로 check 결과를 기록하세요." for key, what in _CHECKS.items()},
    "ci": "필수 CI 검사가 끝나면 같은 커밋의 결과를 pr로 기록하세요.",
    "memory": "Memory 미실행·미판정 또는 재검수에 남은 사례를 확인하세요.",
    "requests": "독립 전송 기록과 대조해 실행을 기록하고, 무전송이면 모델 청구 0도 확인하세요.",
    "retries": "실행별 재시도 건수를 확인해 같은 --run과 새 --event로 보완하세요.",
    "tokens": "캐시를 한 번만 포함한 토큰 합계를 같은 --run과 새 --event로 보완하세요.",
    "billed": "청구 내역과 대조해 add로 bill에 실제 청구액을 기록하세요.",
    "focus": "잰 시간을 confirm으로 확인하거나 바로잡으세요.",
    "minutes": "해당 단계의 참여자별 작업 시간을 합산해 add로 time에 분 단위로 기록하세요.",
    "complete": "검증한 결과를 인계한 뒤 finish로 종료 시각을 기록하세요.",
    "wall_us": "요청 접수부터 인계까지의 경과 시간을 확인하세요.",
}
_ORDER = {code: i for i, code in enumerate(_MISSING)}


def _reason_order(code: str) -> int:
    return _ORDER[code.partition(".")[0]]


def _request_action(row: dict) -> str:
    missing_total = False
    for run in row.get("bedrock") or row["runs"]:
        total = run["total_requests"]
        observed = row["request_ledger"][run["run_key"]]
        if total is None:
            missing_total = True
        elif observed is not None and observed > total:
            return (
                "독립 전송 기록이 실행 합계보다 많습니다. 재시도하거나 덮어쓰지 말고 "
                "비교 쌍을 보존한 채 불일치 원인을 조사하세요."
            )
    if missing_total:
        return (
            "제품을 재실행하지 말고 전체 사용량 요약과 로그를 같은 --run과 새 --event로 "
            "product에 다시 입력하세요."
        )
    return "독립 전송 기록과 대조한 건수를 같은 --run과 새 --event로 보완하세요."


def _focus_action(focus: dict) -> str:
    """먼저 시작한 구간부터 안내한다. 재는 중인 구간은 항상 마지막이다."""
    item = focus["suggestions"][0]
    span = item["span"]
    if span == focus["active"]:
        return f"일을 멈추면 새 --event로 pause --span {span} 실행 후 confirm으로 확인하세요."
    if item["phase"] is None:
        return (
            f"구간 {span}: 잰 시간은 {item['minutes']}분이고 단계를 알 수 없습니다. "
            f"새 --event로 confirm --span {span} --accept --phase에 실제 단계를 지정하세요. "
            "시간이 다르면 --accept 대신 --minutes를 쓰세요."
        )
    return (
        f"구간 {span}: {item['phase']} {item['minutes']}분을 제안합니다. 맞으면 새 --event로 "
        f"confirm --span {span} --accept를, 다르면 --minutes와 --phase로 바로잡으세요."
    )


def _action(summary: dict) -> tuple[str, str]:
    for key in ("risks", "failures", "missing"):
        summary[key].sort(key=_reason_order)
    if summary["risks"]:
        return "P0", _FAILED[summary["risks"][0]]
    if summary["failures"]:
        return "P1", _FAILED[summary["failures"][0]]
    if summary["missing"]:
        code = summary["missing"][0]
        action = _MISSING[code.partition(".")[0]]
        if code == "requests" and summary["facts"].get("runs"):
            action = _request_action(summary["row"])
        elif code == "focus":
            action = _focus_action(summary["facts"]["focus"])
        return "P2", f"{code}: {action}"
    return "P3", "사전 계획으로 전후를 비교하세요. 아직 절감 판정 전입니다."


def _order(entry: dict) -> tuple:
    facts = entry["facts"]
    minutes = facts.get("person_minutes") or {}
    repair = (minutes.get("rework") or 0) + (minutes.get("recovery") or 0)
    return (
        entry["priority"],
        -len(entry["risks"]),
        -len(entry["failures"]),
        -((facts.get("outcomes") or {}).get("failed") or 0),
        -repair,
        -(facts.get("wall_us") or 0),
        entry["work"],
    )


def status(items: list[dict]) -> list[dict]:
    entries = []
    for item in items:
        summary = summarize(item)
        priority, action = _action(summary)
        entries.append(
            {
                "work": item["work"],
                "issue": item["issue"],
                "group": item["group"],
                "priority": priority,
                "next": action,
                "risks": summary["risks"],
                "failures": summary["failures"],
                "missing": summary["missing"],
                "facts": summary["facts"],
            }
        )
    entries.sort(key=_order)
    return entries


def compare(items: list[dict], plan: dict) -> dict:
    groups = plan_groups(plan)
    if not all(isinstance(plan.get(group), dict) for group in groups):
        raise ValueError("invalid_plan")
    fingerprint = plan.get("conditions_hash")

    def side(revision: str) -> dict:
        rows: dict = {group: {} for group in groups}
        for item in items:
            group, case = item["group"], item["case"]
            if (
                item["revision"] != revision
                or item["conditions_hash"] != fingerprint
                or group not in rows
            ):
                continue
            if case in rows[group]:
                raise ValueError("duplicate_case")
            rows[group][case] = summarize(item)["row"]
        return {"conditions_hash": fingerprint, "revision": revision, **rows}

    return compare_records(plan, side(plan.get("before")), side(plan.get("after")))
