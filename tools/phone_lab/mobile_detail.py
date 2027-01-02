"""테스트 가게 한 건만 관찰한다. 모델의 선택을 고치거나 대신 선택하지 않는다."""

import json
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import HTTPException
from langchain_core.runnables import RunnableLambda
from starlette.responses import Response

from app.contracts.mobile_use import Observe, RouteRequest
from app.core import gateway
from app.core.config import ModelRole
from app.core.logging import observers
from app.core.usage import active_usage
from app.interaction.mobile_route import RouteChoice
from app.interaction.mobile_use import Choice
from app.runtime.mobile import MobileSession, Repeated

from .mobile_trace import element_number

APP = "app.hearts.testshop"
GOAL = "테스트 가게 앱에서 딸기 300g 상세 화면만 열어 줘"
TITLE = "딸기 300g 상세 정보"
ROW = "딸기 300g · 6,900원"
# 원문 대신 시험 자료의 별칭만 터미널에 내보낸다. 화면에 없는 글은 외부로도 보내지 않는다.
WORDS = {
    "": None,
    None: None,
    "딸기 500g": "500g",
    "딸기 300g": "300g",
    "7,500원": "price_500",
    "6,900원": "price_300",
    "상세 보기": "detail",
    "뒤로 가기": "back",
    "딸기 500g · 7,500원": "row_500",
    ROW: "row_300",
    "딸기 500g 상세 정보": "title_500",
    TITLE: "title_300",
}


def _items(elements):
    return [
        (
            i,
            e["role"],
            WORDS.get(e["label"], "other"),
            WORDS.get(e.get("context"), "other"),
            e["actions"],
        )
        for i, e in enumerate(elements, 1)
    ]


def _goal_form(goal):
    # 모델이 앱 이름을 app에만 넣거나 띄어쓰기를 바꿔도 원래 목표를 고쳐 쓰지 않는다.
    compact = "".join(goal.split()).removesuffix(".")
    for prefix in ("테스트가게앱에서", "테스트가게에서", ""):
        if compact == prefix + "딸기300g상세화면만열어줘":
            return "exact" if goal == GOAL else "equivalent"
    return "other"


class DetailTrial:
    def __init__(self, *, source):
        self.source = source
        self.id = uuid4()
        self.sequence = 0
        self.route_id = self.run_id = None
        self.approved_goal = None
        self.build_model = gateway.build

    def emit(self, stage, **fields):
        self.sequence += 1
        event = dict(
            case="strawberry-300",
            trial_id=self.id,
            source=self.source,
            sequence=self.sequence,
            run_id=self.run_id,
            stage=stage,
            **fields,
        )
        print(json.dumps(event, default=str, separators=(",", ":")), flush=True)

    def transmission(self, record, name):
        if record["stage"] == "llm" and name in ("Choice", "RouteChoice"):
            self.emit(
                "llm",
                **{
                    k: record.get(k)
                    for k in (
                        "call_id",
                        "parent_call_id",
                        "attempt",
                        "role",
                        "status",
                        "model_id",
                        "error_code",
                        "cost_nano_usd",
                    )
                },
            )

    def install(self, app):
        # phone_lab은 한 프로세스에서 한 번만 실행한다. 일반 채팅으로의 자동 전환도 막는다.
        @app.middleware("http")
        async def restrict(request, call_next):
            path = request.url.path
            if request.method != "GET" and not (
                request.method == "POST"
                and (
                    path in ("/api/auth/google", "/api/runs/mobile-route")
                    or (
                        "x-mobile-token" in request.headers
                        and (path == "/api/runs" or path.endswith(("/mobile", "/cancel")))
                    )
                )
            ):
                reason = "chat_not_allowed" if path == "/api/runs" else "outside_trial"
                self.emit("blocked", reason=reason, status=403)
                return Response(status_code=403)
            response = await call_next(request)
            if path == "/api/runs/mobile-route" or response.status_code >= 400:
                endpoint = {
                    "/api/auth/google": "login",
                    "/api/config": "config",
                    "/api/runs/mobile-route": "route",
                    "/api/runs": "run",
                }.get(path, "mobile" if path.endswith("/mobile") else "other")
                self.emit("http", endpoint=endpoint, status=response.status_code)
            return response

        original = app.router.lifespan_context

        @asynccontextmanager
        async def lifespan(instance):
            gateway.build = self.build
            observers.append(self.transmission)
            try:
                async with original(instance) as state:
                    yield state
            finally:
                observers.remove(self.transmission)
                gateway.build = self.build_model

        app.router.lifespan_context = lifespan
        app.state.mobile_session_factory = self.session

    def session(self, offer, digest, goal):
        if not (
            goal == self.approved_goal
            and offer.platform == "android"
            and offer.allowed_apps == [APP]
            and offer.cart_quantity is None
        ):
            raise HTTPException(403, "승인된 시험 요청이 아닙니다.")
        self.approved_goal = None
        return DetailSession(self, offer, digest, goal)

    def build(self, role, routes):
        schema = {ModelRole.TOOL_SELECT: RouteChoice, ModelRole.MOBILE_PLAN: Choice}.get(role)
        if schema is None or not routes.uses_openai(role):
            raise ValueError("시험에 없는 모델 역할입니다.")
        return DetailModel(self, self.build_model(role, routes), schema)


class DetailModel:
    """Gateway의 전송 재시도 안에서 같은 요청을 관찰한다. SDK와 예산 검사는 그대로 쓴다."""

    def __init__(self, trial, model, schema):
        self.trial = trial
        self.model = model
        self.schema = schema

    def with_structured_output(self, schema):
        if schema is not self.schema:
            raise ValueError("시험에 없는 판단입니다.")
        chain = self.model.with_structured_output(schema)
        trial = self.trial

        async def decide(messages, **options):
            tracker = active_usage.get()
            if tracker is None:
                raise ValueError("모델 호출의 사용량을 확인할 수 없습니다.")
            data = json.loads(messages[1].content)
            if schema is RouteChoice:
                if data != {"message": GOAL} or trial.route_id not in (None, tracker.run_id):
                    raise ValueError("첫 시험 문장만 허용합니다.")
                trial.route_id = tracker.run_id
                trial.emit(
                    "route_input", role=ModelRole.TOOL_SELECT, direct=True, goal_matches=True
                )
                choice = await chain.ainvoke(messages, **options)
                trial.emit("route_choice", basis=choice.device_basis, kind=choice.kind)
                route = choice.route(RouteRequest(**data))
                app_name = "".join(route.app.split())
                app_matches = app_name == "테스트가게"
                goal_form = _goal_form(route.goal)
                no_cart = route.cart_quantity is None
                allowed = (
                    route.kind == "device" and app_matches and goal_form != "other" and no_cart
                )
                trial.emit(
                    "route",
                    kind=route.kind,
                    app_matches=app_matches,
                    app_with_suffix=app_name == "테스트가게앱",
                    goal_form=goal_form,
                    no_cart=no_cart,
                    allowed=allowed,
                )
                if not allowed:
                    # 잘못된 결과를 고쳐 실행하지 않는다. 503이면 Android가 일반 채팅으로 전환한다.
                    trial.emit("blocked", reason="route_outside_consent", response="clarify")
                    return RouteChoice(
                        device_basis="current",
                        kind="clarify",
                        app="",
                        goal="",
                        cart_quantity=None,
                        message="분류 결과가 승인한 시험 범위와 달라 앱을 열지 않았어요.",
                    )
                trial.approved_goal = route.goal
                return choice

            goal_form = _goal_form(data["goal"])
            if tracker.run_id != trial.run_id or goal_form == "other" or data["corrections"]:
                raise ValueError("승인된 실행이 아닙니다.")
            previous = data.get("previous") or {}
            items = data["screen"]["elements"]
            call = tracker.log.parent_call_id
            trial.emit(
                "input",
                role=ModelRole.MOBILE_PLAN,
                call_id=call,
                goal_form=goal_form,
                capabilities=data["capabilities"],
                task_skill=data.get("task_skill", {}).get("id"),
                app_guide=data.get("app_guide", {}).get("id"),
                items=_items(items),
                previous=previous.get("status"),
                op=previous.get("op"),
                row=WORDS.get(previous.get("args", {}).get("item", {}).get("context")),
            )
            choice = await chain.ainvoke(messages, **options)
            number = next((i for i, e in enumerate(items, 1) if e["id"] == choice.target), None)
            trial.emit(
                "choice",
                call_id=call,
                goal_status=choice.goal_status,
                op=choice.op,
                number=number,
                unknown_target=bool(choice.target and not number),
            )
            return choice

        return RunnableLambda(decide)


class DetailSession(MobileSession):
    def __init__(self, trial, offer, digest, goal):
        super().__init__(offer, digest, goal)
        self.trial = trial

    def _observe(self, turn: Observe):
        self.trial.run_id = self.trace.run_id
        screen = turn.screen
        receipt = turn.previous
        self.trial.emit(
            "observe",
            turn_id=turn.turn_id,
            screen_rev=screen.screen_rev,
            items=_items(screen.model_dump()["elements"]),
            comparison=("same" if self._same(screen) else "changed") if receipt else "first",
            receipt_matches=receipt.command_id == self.awaiting if receipt else None,
            status=receipt.status if receipt else None,
        )
        if screen.app_key != APP or any(
            e.label not in WORDS or e.context not in WORDS for e in screen.elements
        ):
            self.trial.emit("blocked", reason="outside_fixture")
            return self._handoff()
        return super()._observe(turn)

    def _arguments(self, choice, screen):
        try:
            return super()._arguments(choice, screen)
        except ValueError as error:
            self.trial.emit(
                "rejected",
                call_index=self.trace.model_calls,
                reason="repeated" if isinstance(error, Repeated) else "validation",
                index=element_number(screen, choice.target),
            )
            raise

    def _issue(self, screen, choice):
        receipt = self.previous and self.previous["status"]
        reply = super()._issue(screen, choice)
        if reply.kind == "command":
            index = element_number(screen, getattr(reply, "target", None))
            item = screen.elements[index - 1] if index else None
            if not (
                len(self.issued) == 1
                and reply.op == "tap"
                and item
                and item.label == "상세 보기"
                and item.context == ROW
            ):
                self.trial.emit("blocked", reason="outside_consent", op=reply.op, index=index)
                return self._handoff()
            self.trial.emit(
                "command",
                validated=True,
                op=reply.op,
                index=index,
                call_index=self.trace.model_calls,
                command_id=reply.command_id,
                screen_rev=reply.screen_rev,
            )
        elif reply.kind == "done":
            index = element_number(screen, choice.target)
            self.trial.emit(
                "evidence",
                call_index=self.trace.model_calls,
                index=index,
                title_matches=bool(index and screen.elements[index - 1].label == TITLE),
                applied=receipt == "applied",
            )
        return reply

    async def turn(self, turn):
        reply = await super().turn(turn)
        if reply.kind in ("handoff", "done", "command"):
            self.trial.emit("reply", kind=reply.kind, turn_id=turn.turn_id, request=turn.kind)
        return reply
