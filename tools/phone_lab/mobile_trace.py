"""일반 서버의 모바일 실행에서 기기 관찰, 실제 전송, 모델 선택과 명령을 한 호출로 대조한다.

모델의 선택과 명령을 바꾸지 않는다. 화면 원문 대신 시험자가 지정한 낱말이 있는 순번만 출력한다."""

import json
from datetime import datetime
from time import monotonic

from app.contracts.mobile_use import Element, Observe
from app.core import gateway
from app.core.logging import observers
from app.core.usage import active_usage
from app.interaction import mobile_guides
from app.runtime.mobile import MobileSession

SCHEMAS = {"Choice", "VisualChoice", "RouteChoice"}


def element_number(screen, target) -> int | None:
    """기기 항목 ID가 이 화면에서 몇 번째인지. 모델도 1부터 센다."""
    return next((i for i, e in enumerate(screen.elements, 1) if e.id == target), None)


def compare(observed: list[Element], sent: list[dict]) -> dict:
    """기기가 보낸 항목과 전송된 항목. 서버가 동작만 뺀 항목은 글이 사라진 것과 구분한다."""

    def text(e):
        return e["role"], e["label"], e.get("context")

    source = [e.model_dump(exclude_none=True) for e in observed]
    return {
        "same_text": [text(e) for e in source] == [text(e) for e in sent],
        "actions_removed": [
            i
            for i, (a, b) in enumerate(zip(source, sent, strict=False), 1)
            if a["actions"] != b["actions"]
        ],
    }


class Trace:
    def __init__(self, words: list[str], compare_guide: str | None = None):
        self.words = words
        # 실행마다 A(이 안내를 뺌)와 B(제공)를 번갈아 쓴다. 나머지 안내와 코드는 같다.
        self.compare_guide = compare_guide
        self.arm = None
        self.sessions: dict = {}
        self.goal = None

    def emit(self, stage, run=None, **fields):
        now = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        event = {"t": now, "run": run and str(run)[:8], "stage": stage, **fields}
        print(json.dumps(event, default=str, ensure_ascii=False), flush=True)

    def named(self, text) -> list[str]:
        return [w for w in self.words if w.casefold() in (text or "").casefold()]

    def places(self, elements: list[dict]) -> dict[str, list[str]]:
        """낱말이 이름에 있으면 '3', 주변 글에만 있으면 '3c'. 누를 수 없으면 뒤에 '-'를 붙인다."""
        found: dict[str, list[str]] = {}
        for i, e in enumerate(elements, 1):
            label = self.named(e["label"])
            for word in dict.fromkeys(label + self.named(e.get("context"))):
                mark = ("" if word in label else "c") + ("" if e["actions"] else "-")
                found.setdefault(word, []).append(f"{i}{mark}")
        return found

    def install(self, app) -> None:
        build = gateway.build

        def watched(role, routes=None):
            model = build(role, routes)
            if client := getattr(model, "root_async_client", None):
                hooks = client._client.event_hooks["response"]
                if self.received not in hooks:
                    hooks.append(self.received)
            return model

        def guide(*args, **kwargs):
            hidden = self.compare_guide if self.arm == "A" else None
            found = mobile_guides.candidates(*args, **kwargs)
            return next((g for g in found if g["id"] != hidden), None)

        if self.compare_guide:
            mobile_guides.app_guide = guide
        gateway.build = watched
        observers.append(self.usage)
        app.state.mobile_session_factory = lambda *args: TracedSession(self, *args)

    def usage(self, record, name) -> None:
        if record["stage"] == "llm" and name in SCHEMAS:
            keys = ("attempt", "status", "error_code", "sdk_ms", "cost_nano_usd")
            self.emit(
                "llm",
                record["run_id"],
                call=str(record.get("parent_call_id"))[:8],
                **{k: record[k] for k in keys if k in record},
            )

    async def received(self, response) -> None:
        """OpenAI가 응답한 요청의 본문. 서버가 보내려던 값이 아니라 실제로 전송한 값이다."""
        body = json.loads(response.request.content)
        names = {tool.get("name") for tool in body.get("tools", [])} & SCHEMAS
        tracker = active_usage.get()
        if not names or tracker is None:
            return
        run, call = tracker.run_id, str(tracker.log.parent_call_id)[:8]
        content = body["input"][-1]["content"]
        data = json.loads(content if isinstance(content, str) else content[0]["text"])
        await response.aread()
        output = response.json().get("output", []) if response.status_code == 200 else []
        picked = next((json.loads(o["arguments"]) for o in output if o.get("name") in names), {})
        common = {"call": call, "http": response.status_code, "model": body["model"]}
        blocks = [o.get("type") for o in output]
        if "RouteChoice" in names:
            self.goal = picked.get("goal")
            self.emit(
                "route",
                run,
                **common,
                previous=bool(data.get("previous")),
                blocks=blocks,
                kind=picked.get("kind"),
                app_in_message=(picked.get("app") or "\0") in data["message"],
                goal_exact=self.goal == data["message"],
                cart_quantity=picked.get("cart_quantity"),
            )
            return
        elements = data["screen"]["elements"]
        session = self.sessions.get(run)
        observed = session.screen.elements if session and session.screen else []
        previous = data.get("previous") or {}
        self.emit(
            "input",
            run,
            **common,
            items=len(elements),
            **compare(observed, elements),
            task_skill=data.get("task_skill", {}).get("id"),
            app_guide=data.get("app_guide", {}).get("id"),
            retry="방금 고른 동작은 실행하지 않았다" in str(body["input"][0]["content"]),
            previous=previous.get("status"),
            cart_verified=data.get("cart_verified", False),
            words=self.places(elements),
        )
        target, direction = picked.get("target") or "", picked.get("direction")
        item = (
            elements[int(target) - 1]
            if target.isdecimal() and 0 < int(target) <= len(elements)
            else {}
        )
        self.emit(
            "choice",
            run,
            call=call,
            blocks=blocks,
            goal_status=picked.get("goal_status"),
            op=picked.get("op"),
            # 모델이 번호나 방향 자리에 화면 글을 적을 수 있다. 약속한 값만 그대로 출력한다.
            number=target if item else ("invalid" if target else None),
            direction=direction
            if direction in ("up", "down")
            else ("invalid" if direction else None),
            label=self.named(item.get("label")),
            context=self.named(item.get("context")),
            message=self.named(picked.get("message")),
        )


class TracedSession(MobileSession):
    def __init__(self, trace: Trace, offer, digest, goal):
        super().__init__(offer, digest, goal)
        self.lab = trace
        self.run = None
        self.started = monotonic()
        self.rejected = self.model_message = None
        if trace.compare_guide:
            trace.arm = "B" if trace.arm == "A" else "A"
        trace.emit(
            "start",
            arm=trace.arm,
            app=offer.allowed_apps[0],
            goal_from_route=goal == trace.goal,
            cart_quantity=offer.cart_quantity,
            capabilities=offer.capabilities,
        )

    def _observe(self, turn: Observe):
        self.run = self.trace.run_id
        self.lab.sessions[self.run] = self
        receipt = turn.previous
        self.lab.emit(
            "observe",
            self.run,
            rev=turn.screen.screen_rev,
            items=len(turn.screen.elements),
            page=("same" if self._same(turn.screen) else "changed") if receipt else "first",
            receipt=receipt and receipt.status,
            receipt_matches=receipt and receipt.command_id == self.awaiting,
            words=self.lab.places([e.model_dump() for e in turn.screen.elements]),
        )
        return super()._observe(turn)

    def _arguments(self, choice, screen):
        try:
            return super()._arguments(choice, screen)
        except ValueError as error:
            # 마지막 재시도는 _plan과 _issue에서 두 번 검사한다. 이유는 서버의 고정 문구다.
            if self.rejected != self.trace.model_calls:
                self.rejected = self.trace.model_calls
                self.lab.emit("rejected", self.run, op=choice.op, reason=str(error))
            raise

    def _issue(self, screen, choice):
        self.model_message = choice and choice.message
        reply = super()._issue(screen, choice)
        if reply.kind == "command":
            self.lab.emit(
                "command",
                self.run,
                op=reply.op,
                number=element_number(screen, getattr(reply, "target", None)),
                id=str(reply.command_id)[:8],
            )
        return reply

    def end(self, status, message):
        if not self.closed.is_set():
            from_model = message == self.model_message
            self.lab.emit(
                "end",
                self.run,
                status=status.value,
                by="model" if from_model else "server",
                # 모델의 답에는 화면 내용이 있을 수 있다. 서버의 고정 문구만 그대로 출력한다.
                message=self.lab.named(message) if from_model else message,
                commands=len(self.issued),
                model_calls=self.trace.model_calls if self.run else 0,
                seconds=round(monotonic() - self.started, 1),
            )
            self.lab.sessions.pop(self.run, None)
        super().end(status, message)
