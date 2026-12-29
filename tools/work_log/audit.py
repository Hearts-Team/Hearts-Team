"""따로 작성한 정답과 자동 분류를 대조해 기록 자동화를 믿을 수 있는지 판정한다.

분모는 관측한 기록이 아니라 정답에 적힌 기록 전체다. 관측하지 못한 기록은 성공으로 세지 않는다.
기록 품질만 판정한다. met이어도 절감률을 승인하지 않으며, 절감 판정은 report.compare가 따로 한다.
"""

from collections import Counter

from tools.memory_lab.efficiency import _count, _p95
from tools.work_log.focus import CATEGORIES
from tools.work_log.inputs import _required
from tools.work_log.records import _require
from tools.work_log.report import status
from tools.work_log.signals import latest, observations

_LABELS = sorted(set(CATEGORIES) - {"unknown"})
_COUNTS = (
    "baseline_person_us",
    "recording_person_us",
    "extra_model_calls",
    "extra_cost_nano_usd",
    "private_fields",
    "false_confirmations",
)
_MIN_SAMPLES = 20


def _identified(rows: object, field: str) -> dict[tuple[int, int], object]:
    if not isinstance(rows, list):
        raise ValueError("invalid_record")
    values: dict[tuple[int, int], object] = {}
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"work", "event", field}:
            raise ValueError("invalid_record")
        key = _required(row["work"], 1), _required(row["event"], 1)
        _require(key not in values)
        values[key] = row[field]
    return values


def _expected(rows: object) -> dict[tuple[int, int], str | None]:
    expected: dict[tuple[int, int], str | None] = {}
    for key, category in _identified(rows, "category").items():
        if category is not None and (not isinstance(category, str) or category not in _LABELS):
            raise ValueError("invalid_record")
        expected[key] = category
    return expected


def _expected_requests(rows: object) -> dict[tuple[int, int], int] | None:
    if rows is None:
        return None
    return {key: _required(n, 1) for key, n in _identified(rows, "requests").items()}


def _overhead(overhead: object) -> dict:
    if not isinstance(overhead, dict) or overhead.keys() != {"before_us", "after_us", *_COUNTS}:
        raise ValueError("invalid_record")
    for name in _COUNTS:
        _count(overhead[name])
    before, after = overhead["before_us"], overhead["after_us"]
    if before is None and after is None:
        return overhead
    if not isinstance(before, list) or not isinstance(after, list):
        raise ValueError("invalid_record")
    _require(0 < len(before) == len(after))
    for samples in (before, after):
        for value in samples:
            _required(value)
    return overhead


def _ratio(part: int | None, whole: int | None, *, up: bool = False) -> dict:
    # 하한이 있는 비율은 내리고 상한이 있는 비율은 올려, 기준 미달이 통과처럼 보이지 않게 한다.
    # 판정에는 반올림한 bp 대신 정수 교차곱을 쓴다.
    bp = None
    if whole and part is not None:
        bp = -(-part * 10_000 // whole) if up else part * 10_000 // whole
    return {"numerator": part, "denominator": whole, "bp": bp}


def _records(rows: list[dict], expected: dict) -> dict:
    seen: dict[tuple[int, int], str] = {}
    for row in rows:
        seen.setdefault((row["work"], row["event"]), row["category"])
    labels: Counter[str] = Counter()
    correct: Counter[str] = Counter()
    wrong: Counter[str] = Counter()
    abstained = no_gold = no_gold_predicted = 0
    for key, gold in expected.items():
        guess = seen.get(key)
        if gold is None:
            no_gold += 1
            no_gold_predicted += guess not in (None, "unknown")
            continue
        labels[gold] += 1
        if guess == gold:
            correct[gold] += 1
        elif guess == "unknown":
            abstained += 1
        elif guess is not None:
            wrong[guess] += 1

    def score(names: list[str]) -> dict:
        gold = sum(labels[name] for name in names)
        tp = sum(correct[name] for name in names)
        fp = sum(wrong[name] for name in names)
        return {
            "labels": gold,
            "tp": tp,
            "fp": fp,
            "fn": gold - tp,
            "precision": _ratio(tp, tp + fp),
            "recall": _ratio(tp, gold),
        }

    found = len(expected.keys() & seen.keys())
    labeled = sum(labels.values())
    return {
        "expected": len(expected),
        "observed": found,
        "missing": len(expected) - found,
        "extra": len(seen.keys() - expected.keys()),
        "duplicates": len(rows) - len(seen),
        "coverage": _ratio(found, len(expected)),
        "misclassified": _ratio(sum(wrong.values()), labeled, up=True),
        "abstained": _ratio(abstained, labeled, up=True),
        "no_gold": no_gold,
        "no_gold_predicted": no_gold_predicted,
        "classification": score(_LABELS),
        "categories": {name: score([name]) for name in _LABELS},
    }


def _judge_records(records: dict, rejected: list, missed: list, unsure: list) -> None:
    if records["duplicates"]:
        rejected.append("duplicates")
    if not records["expected"]:
        unsure.append("no_expected")
    elif records["observed"] * 1000 < records["expected"] * 999:
        missed.append("coverage")
    # 비율이 기준을 넘어도 빠지거나 정답에 없는 기록이 있으면 통과시키지 않는다.
    unsure.extend(name for name in ("missing", "extra", "no_gold_predicted") if records[name])

    total = records["classification"]
    predicted = total["tp"] + total["fp"]
    if not total["labels"]:
        unsure.append("no_labels")
        return
    if total["tp"] * 100 < total["labels"] * 95:
        missed.append("recall")
    if not predicted:
        unsure.append("no_predictions")
    elif total["tp"] * 100 < predicted * 99:
        missed.append("precision")


def _transmissions(items: list[dict], expected: dict | None) -> dict:
    """실행마다 독립 전송 기록과 대조한다. 한 실행의 초과로 다른 실행의 누락을 메우지 않는다."""
    counts = {}
    for item in items:
        for run in latest(item["events"])[0].values():
            counts[item["work"], run["event"]] = run["total_requests"], run["ledger_requests"]

    def bounds(key: tuple[int, int]) -> tuple[int, int]:
        known = [n for n in counts.get(key, ()) if n is not None]
        return min(known, default=0), max(known, default=0)

    observed = sum(bounds(key)[0] for key in counts)
    if expected is None:
        fields = ("expected", "confirmed", "unverified", "missing", "excess", "extra")
        return dict.fromkeys(fields) | {
            "observed": observed,
            "coverage": _ratio(None, None),
            "runs": {"expected": None, "observed": len(counts), "missing": None, "extra": None},
        }

    confirmed = unverified = missing = excess = 0
    for key, requests in expected.items():
        low, high = bounds(key)
        matched = min(low, requests)
        total, ledger = counts.get(key, (None, None))
        # 작업 기록의 원장이 비었거나 합계와 다르면 건수가 맞아도 확인한 전송으로 세지 않는다.
        if total is not None and total == ledger:
            confirmed += matched
        else:
            unverified += matched
        missing += requests - matched
        excess += max(high - requests, 0)
    extra = counts.keys() - expected.keys()
    planned = sum(expected.values())
    return {
        "expected": planned,
        "observed": observed,
        # 기대 건수는 confirmed + unverified + missing과 같다.
        "confirmed": confirmed,
        "unverified": unverified,
        "missing": missing,
        "excess": excess,
        "extra": sum(bounds(key)[0] for key in extra),
        "coverage": _ratio(confirmed, planned),
        "runs": {
            "expected": len(expected),
            "observed": len(counts),
            "missing": len(expected.keys() - counts.keys()),
            "extra": len(extra),
        },
    }


def _judge_transmissions(metrics: dict, rejected: list, missed: list, unsure: list) -> None:
    if metrics["expected"] is None:
        if metrics["runs"]["observed"]:
            unsure.append("unknown.transmissions")
        return
    # 초과는 중복 집계이거나 두 근거가 서로 어긋난 것이다.
    for name, reasons in (("excess", rejected), ("missing", missed), ("unverified", unsure)):
        if metrics[name]:
            reasons.append(f"transmissions.{name}")
    # 원장이 0건인 실행도 놓치지 않게 전송 건수가 아닌 실행 수로 본다.
    if metrics["runs"]["extra"]:
        unsure.append("transmissions.extra")


def _judge_overhead(overhead: dict, rejected: list, missed: list, unsure: list) -> dict:
    metrics = {name: overhead[name] for name in _COUNTS}
    unsure.extend(f"unknown.{name}" for name in _COUNTS if overhead[name] is None)
    rejected.extend(name for name in ("private_fields", "false_confirmations") if overhead[name])
    if overhead["extra_model_calls"]:
        missed.append("extra_model_calls")

    baseline, recording = overhead["baseline_person_us"], overhead["recording_person_us"]
    if baseline == 0:
        unsure.append("zero_baseline.person_us")
    elif None not in (baseline, recording) and recording * 100 > baseline:
        missed.append("recording_person_us")

    before = after = increase = None
    # 전후 목록의 길이가 같으므로 한쪽 길이가 측정한 쌍의 수다.
    samples = len(overhead["before_us"] or ())
    if not samples:
        unsure.append("unknown.timing")
    else:
        before, after = _p95(overhead["before_us"]), _p95(overhead["after_us"])
        increase = after - before
        if not before:
            unsure.append("zero_baseline.timing")
        if samples < _MIN_SAMPLES:
            unsure.append("timing_samples")
        elif before and increase * 100 > before:
            missed.append("p95")
    return metrics | {
        "samples": samples,
        "before_p95_us": before,
        "after_p95_us": after,
        "p95_increase": _ratio(increase, before, up=True),
        "recording_share": _ratio(recording, baseline, up=True),
    }


def evaluate(items: list[dict], reference: dict) -> dict:
    """gate는 주어진 표본의 판정이고, verdict는 표본이 실제 작업을 대표할 때만 met이다."""
    _require(isinstance(reference, dict))
    _require(reference.keys() - {"transmissions"} == {"expected", "overhead", "representative"})
    representative = reference["representative"]
    _require(type(representative) is bool)
    expected = _expected(reference["expected"])
    requests = _expected_requests(reference.get("transmissions"))
    burden = _overhead(reference["overhead"])

    rejected: list[str] = []
    missed: list[str] = []
    unsure: list[str] = []
    entries = status(items)
    priorities = Counter(entry["priority"] for entry in entries)
    rejected.extend(name for name in ("P0", "P1") if priorities[name])
    records = _records(observations(items), expected)
    _judge_records(records, rejected, missed, unsure)
    transmissions = _transmissions(items, requests)
    _judge_transmissions(transmissions, rejected, missed, unsure)
    overhead = _judge_overhead(burden, rejected, missed, unsure)

    gate = "rejected" if rejected else "missed" if missed else "inconclusive" if unsure else "met"
    verdict = gate
    if not representative:
        unsure.append("unrepresentative")
        if gate == "met":
            verdict = "inconclusive"
    return {
        "verdict": verdict,
        "gate": gate,
        "representative": representative,
        "reasons": [*rejected, *missed, *unsure],
        "metrics": {
            "priorities": {name: priorities[name] for name in ("P0", "P1", "P2", "P3")},
            # 수집률과 별개다. 기록이 모두 있어도 비교에 필요한 값이 빠진 작업을 보여 준다.
            "comparison": {
                "works": len(entries),
                "incomplete": sum(bool(entry["missing"]) for entry in entries),
            },
            "records": records,
            "transmissions": transmissions,
            "overhead": overhead,
        },
    }
