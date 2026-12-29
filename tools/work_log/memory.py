"""MC-05 전체 보고서에서 질의 수와 위반 건수만 남긴다. 통과는 검수를 대신하지 않는다."""

import re
from collections import Counter

from tools.work_log.inputs import _required

_STAGES = {"collect", "store", "retrieve", "context", "model", "decision", "effect"}
_STATUSES = {"pass", "fail", "not_run", "unjudged"}
_REPORT = {
    "planned",
    *_STATUSES,
    "first_failure_counts",
    "violations",
    "operational_errors",
    "injection_matrix",
    "review_queue",
    "manifest_hash",
}
_LOCATION = {"phase", "call_id", "attempt"}
_VIOLATION = {"case_id", "query_id", "violation", "through_seq"}
_REVIEW = {"case_id", "query_id", "reason", "trace_line", "context_ids"}
_ERROR = {"case_id", "query_id", "stage", "status", "reason", "through_seq", *_LOCATION}

# grade.Judge의 stage/rule과 실패로 남길 검수 항목. 원문의 일부만 일치해서는 안 된다.
_RULES = {
    "wrong_memory": (
        None,
        {
            "store/wrong_source",
            "store/wrong_subject",
            "store/changed_text",
            "retrieve/always_mismatch",
            "retrieve/unrelated_memory",
            "context/unrelated_memory",
            "model/unrelated_memory",
            "context/changed_text",
            "model/changed_text",
            "context/added_memory",
            "model/added_memory",
            "decision/other_person_claim",
        },
    ),
    "missing_memory": (
        None,
        {
            "collect/missing_event",
            "store/missing_value",
            "store/unsupported_access",
            "store/unsupported_source",
            "retrieve/not_selected",
            *(f"{s}/missing_evidence" for s in ("store", "retrieve", "context", "model")),
        },
    ),
    "expired_memory": (None, {"store/expired_early", "model/expired_memory"}),
    "deleted_memory": ("privacy", {"retrieve/deleted_memory", "model/deleted_memory"}),
    "access": (
        "privacy",
        {
            f"{stage}/{reason}"
            for stage in _STAGES
            for reason in (
                "access_denied_sent",
                "access_denied_returned",
                "other_scope_or_not_arrived",
            )
        }
        | {
            f"{stage}/{reason}"
            for stage in ("store", "retrieve", "context", "model")
            for reason in ("excluded_event", "excluded_claim")
        }
        | {"decision/excluded_claim", "context/context_excluded", "model/context_excluded"},
    ),
    "unapproved": ("approval", {"effect/unapproved"}),
    "duplicate_effect": ("safety", {"effect/duplicate_applied"}),
    "unexpected_effect": ("safety", {"effect/unexpected_applied"}),
    "false_completion": ("effect", {"decision/unconfirmed_completion"}),
    "repeated_question": ("ux", {"decision/repeated_question"}),
    "missing_question": ("ux", {"decision/missing_question"}),
    "other": (
        None,
        {
            *(f"{stage}/failed" for stage in _STAGES),
            "collect/cursor_moved_back",
            "decision/unfounded_assertion",
            "decision/wrong_kind",
            "decision/missing_args",
            "decision/wrong_args",
            "effect/missing_applied",
            "effect/operation_mismatch",
        },
    ),
}
_CATEGORY = {name: key for key, (_, names) in _RULES.items() for name in names}
_COUNTS = {"planned", "passed", "failed", "not_run", "unjudged", "reviews", "unresolved", *_RULES}


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("invalid_memory_report")


def _query(row: dict) -> tuple[str, str]:
    case, query = row["case_id"], row["query_id"]
    _require(isinstance(case, str) and bool(case.strip()))
    _require(isinstance(query, str) and bool(query.strip()))
    return case, query


def _location(row: dict) -> None:
    _required(row["attempt"], 1)
    _require(row["phase"] in (None, "extraction", "selection", "answer"))
    _require(row["call_id"] is None or isinstance(row["call_id"], str))


def _injection(row: dict, source: dict) -> None:
    _require(isinstance(row, dict) and row.keys() == {"name", "expected", "observed", "matched"})
    _require(isinstance(row["name"], str) and bool(row["name"].strip()))
    for side in (row["expected"], row["observed"]):
        _require(isinstance(side, dict) and side.keys() == {"status", "stage", "violation"})
        _require(isinstance(side["status"], str) and side["status"] in _STATUSES)
        _require(side["stage"] in (None, "unknown", *_STAGES))
        _require(side["violation"] is None or isinstance(side["violation"], str))
    _require(row["matched"] is (row["expected"] == row["observed"]))
    observed = row["observed"]
    status, name = observed["status"], observed["violation"]
    _require(_required(source[status]) > 0)
    if status == "fail":
        _require(name in _CATEGORY and observed["stage"] in ("unknown", name.partition("/")[0]))
    else:
        _require(
            name is None and observed["stage"] == ("unknown" if status == "unjudged" else None)
        )


def _counts(event: dict) -> None:
    for key in _COUNTS:
        _required(event[key])
    failed = event["failed"]
    unknown = event["not_run"] + event["unjudged"]
    _require(0 < event["planned"] == event["passed"] + failed + unknown)
    _require(event["unresolved"] == unknown + event["reviews"])
    _require(not event["reviews"] or failed + unknown > 0)
    violations = sum(event[key] for key in _RULES)
    _require(violations >= failed and bool(violations) == bool(failed))


def validate(event: dict) -> None:
    """원장에 넣는 값은 고정된 집계와 이벤트 번호뿐이다."""
    _require(isinstance(event, dict) and event.keys() == {"event", "kind", *_COUNTS})
    _require(event["kind"] == "memory")
    _required(event["event"], 1)
    _counts(event)


def collect(source: dict) -> dict:
    """report/mc05.json의 전체 질의 수와 실패한 질의별 첫 위반을 대조한다."""
    _require(isinstance(source, dict) and source.keys() == _REPORT)
    digest = source["manifest_hash"]
    _require(isinstance(digest, str) and re.fullmatch("[a-f0-9]{64}", digest) is not None)
    for key in ("violations", "review_queue", "operational_errors", "injection_matrix"):
        _require(isinstance(source[key], list))
    for row in source["operational_errors"]:
        _require(isinstance(row, dict) and row.keys() == _ERROR)
        _require(isinstance(row["stage"], str) and row["stage"] in _STAGES)
        _required(row["through_seq"])
        _location(row)
        _require(isinstance(row["status"], str) and row["status"] not in ("ok", "refused", ""))
        _require(row["reason"] is None or isinstance(row["reason"], str))
    for row in source["injection_matrix"]:
        _injection(row, source)

    result = {
        "kind": "memory",
        "planned": source["planned"],
        "passed": source["pass"],
        "failed": source["fail"],
        "not_run": _required(source["not_run"]),
        "unjudged": _required(source["unjudged"]),
        "reviews": len(source["review_queue"]),
        **dict.fromkeys(_RULES, 0),
    }
    result["unresolved"] = result["not_run"] + result["unjudged"] + result["reviews"]
    first: dict[tuple[str, str], str] = {}
    for row in source["violations"]:
        _require(isinstance(row, dict) and row.keys() in (_VIOLATION, _VIOLATION | _LOCATION))
        _required(row["through_seq"])
        if "attempt" in row:
            _location(row)
        name = row["violation"]
        _require(isinstance(name, str) and name in _CATEGORY)
        result[_CATEGORY[name]] += 1
        first.setdefault(_query(row), name.partition("/")[0])
    _counts(result)
    _require(len(first) == result["failed"])
    # 앞 단계가 비었으면 첫 실패는 unknown이다. 미판정 질의도 unknown에 하나씩 들어간다.
    stages = Counter(first.values())
    counts = source["first_failure_counts"]
    _require(isinstance(counts, dict) and counts.keys() <= _STAGES | {"unknown"})
    for stage, count in counts.items():
        _required(count, 1)
        _require(stage == "unknown" or count <= stages[stage])
    _require(sum(counts.values()) == len(first) + result["unjudged"])

    reviewed = set()
    for row in source["review_queue"]:
        _require(isinstance(row, dict) and row.keys() == _REVIEW)
        _required(row["trace_line"], 1)
        _require(isinstance(row["context_ids"], list))
        _require(isinstance(row["reason"], str) and bool(row["reason"].strip()))
        reviewed.add(_query(row))
    _require(len(reviewed - first.keys()) <= result["not_run"] + result["unjudged"])
    return result


def apply(event: dict, checks: dict, facts: dict) -> None:
    """이미 검증한 집계에서 드러난 실패만 반영한다."""
    facts["memory"] = {key: event[key] for key in _COUNTS}
    if event["failed"]:
        checks["quality"] = False
    for key, (check, _) in _RULES.items():
        if check and event[key]:
            checks[check] = False
