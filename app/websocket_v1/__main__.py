"""표준 입력으로 단일 메시지 또는 설계 예시 묶음을 읽는 오프라인 검증기."""

import argparse
import json
import sys

from . import PROTOCOL, InvalidMessage, _dump, _read_json, encode_message, schema, validate_message


def check_examples(text: str) -> dict[str, int]:
    document = _read_json(text)
    if not isinstance(document, dict) or document.get("protocol") != PROTOCOL:
        raise InvalidMessage("invalid_protocol")
    cases = document.get("cases")
    if not isinstance(cases, list) or not cases:
        raise InvalidMessage("missing_cases")
    count = 0
    types = set()
    for number, case in enumerate(cases, 1):
        steps = case.get("steps") if isinstance(case, dict) else None
        if not isinstance(steps, list) or not steps:
            raise InvalidMessage(f"case {number}: missing_steps")
        sent = set()
        before = count
        for index, step in enumerate(steps, 1):
            where = f"case {number}, step {index}"
            if not isinstance(step, dict):
                raise InvalidMessage(f"{where}: invalid_step")
            sender = step.get("from")
            if (
                sender == "scenario"
                and set(step) == {"from", "note"}
                and isinstance(step["note"], str)
            ):
                continue
            obj = step.get("message")
            try:
                message = validate_message(_dump(obj), sender=sender)
                decoded = json.loads(encode_message(message, sender=sender))
                # Python의 딕셔너리 비교는 True와 1, False와 0을 같게 본다.
                if json.dumps(decoded, sort_keys=True) != json.dumps(obj, sort_keys=True):
                    raise InvalidMessage("round_trip_mismatch")
            except InvalidMessage as exc:
                raise InvalidMessage(f"{where}: {exc}") from None

            # 같은 사례에서 보낸 명령 또는 원 명령 조회에만 응답할 수 있다.
            # 일부 예시는 ACK 유실·재접속을 다루므로 반대 방향의 전수 일치는 요구하지 않는다.
            if message.type in (
                "command",
                "command.status",
                "ack",
                "error",
                "stop_status",
            ) and obj.get("command_id"):
                key = (
                    obj.get("run_id"),
                    obj.get("sub_id"),
                    obj.get("conversation_id"),
                    obj["command_id"],
                )
                if sender == "app":
                    sent.add(key)
                elif key not in sent:
                    raise InvalidMessage(f"{where}: unmatched_command")
            types.add(message.type)
            count += 1
        if count == before:
            raise InvalidMessage(f"case {number}: missing_messages")
    return {"cases": len(cases), "messages": count, "types": len(types)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    for operation in ("check", "schema"):
        commands.add_parser(operation).add_argument("sender", choices=("app", "server"))
    commands.add_parser("examples")
    args = parser.parse_args()
    try:
        if args.operation == "schema":
            print(json.dumps(schema(args.sender), indent=2, ensure_ascii=False))
        else:
            text = sys.stdin.buffer.read().decode("utf-8")
            if args.operation == "examples":
                print(json.dumps(check_examples(text)))
            else:
                message = validate_message(text, sender=args.sender)
                print(json.dumps({"type": message.type}))
    except UnicodeDecodeError:
        print("invalid_utf8", file=sys.stderr)
        return 1
    except InvalidMessage as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
