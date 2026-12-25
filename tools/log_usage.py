"""표준 입력의 공통 로그에서 실제 전송만 키별로 합산한다. 원문은 출력하지 않는다."""

import json
import sys
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from uuid import UUID

from app.core.budget import NANO
from app.core.config import ModelRole
from app.core.logging import SCHEMA


@dataclass
class _Totals:
    roles: Counter = field(default_factory=Counter)
    retries: int = 0
    inputs: int = 0
    outputs: int = 0
    cost: int = 0
    missing_usage: int = 0
    missing_cost: int = 0

    def add(self, row, role: ModelRole):
        self.roles[role] += 1
        self.retries += int(row["attempt"] > 1)
        inputs, outputs = row.get("input_tokens"), row.get("output_tokens")
        if type(inputs) is int and type(outputs) is int and min(inputs, outputs) >= 0:
            self.inputs += inputs
            self.outputs += outputs
        else:
            self.missing_usage += 1
        cost = row.get("cost_nano_usd")
        if type(cost) is int and cost >= 0:
            self.cost += cost
        else:
            self.missing_cost += 1

    def report(self):
        return {
            "requests": self.roles.total(),
            "requests_by_role": dict(self.roles),
            "retries": self.retries,
            "input_tokens": None if self.missing_usage else self.inputs,
            "output_tokens": None if self.missing_usage else self.outputs,
            "estimated_cost_usd": None if self.missing_cost else self.cost / NANO,
            "missing_usage": self.missing_usage,
            "missing_cost": self.missing_cost,
        }


def aggregate(lines: Iterable[str]) -> list[dict]:
    """한 조회 구간 내에서 같은 전송의 로그를 여러 번 읽어도 한 번만 센다."""
    seen = set()
    totals = {}
    for line in lines:
        # Uvicorn의 로그 수준과 Docker의 시각 접두사를 허용한다.
        start = line.find("{")
        if start == -1:
            continue
        try:
            row = json.loads(line[start:])
            if row.get("schema") != SCHEMA or row.get("stage") != "llm":
                continue
            attempt = row["attempt"]
            if type(attempt) is not int or attempt < 1:
                continue
            identity = (UUID(row["run_id"]), UUID(row["call_id"]), attempt)
            key = str(UUID(row["key_id"])) if "key_id" in row else None
            role = ModelRole(row["role"])
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if identity not in seen:
            seen.add(identity)
            totals.setdefault(key, _Totals()).add(row, role)
    return [{"key_id": key, **total.report()} for key, total in totals.items()]


if __name__ == "__main__":
    print(json.dumps(aggregate(sys.stdin), indent=2))
