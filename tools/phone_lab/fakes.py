"""휴대폰 시험에서 외부로 나가는 Google, KAT, 모델 요청에만 응답한다."""

import asyncio
import json
import re
import secrets
import time
from contextlib import asynccontextmanager, suppress
from copy import copy
from datetime import datetime, timedelta
from uuid import uuid4

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langchain_core.runnables import RunnableLambda

from app.contracts.mobile_use import Screen
from app.integration.connectors.google_calendar import EVENTS
from app.integration.connectors.kat import RESULT_PATH
from app.integration.notice_times import SEOUL
from app.integration.notices import NoticeReading
from app.interaction import mobile_cart
from app.interaction.mobile_route import RouteChoice
from app.interaction.mobile_use import Choice
from app.memory.extraction import Extraction, Statement
from app.memory.retrieval import Selection
from app.proactivity.memory_proposals import ProposalChoice
from app.proactivity.reasoning import Reading
from tools.memory_lab.request import read_memory_request

from .appointments import LESSON, LESSON_TIME
from .evidence import PREFERENCE, refuses
from .journey import Journey
from .returns import SELLER_REPLY

OWNER = "phone_lab"
CLIENT_ID = "phone-lab.apps.googleusercontent.com"
SUMMARY = "시험 매장은 오후 8시까지 영업해요."
RING_DELAY = 1.0
TALK_DELAY = 3.0
PHONE = re.compile(r"전화|통화|\b(?:phone|call)\b", re.I)
# 대역은 민감도를 판정할 수 없다. 전화 선호 실험에 쓰는 표현 밖의 말은 저장하지 않는다.
_PHONE_ONLY = re.compile(
    r"(?:나|내가|저는|제가|모르는|낯선|곳에|데|가게에|전화|통화|발신|하는|하기|걸기|거|게|은|는|이|가|을|를|에|"
    r"진짜|너무|정말|싫어|부담스러워|부담돼서|부담돼|무서워|어려워|불편하니|떨려서|네가|너가|비서가|대신|직접|"
    r"걸어|해|할게|줘|줄래|주면|몰라도|좋겠어|위임하고|싶어|앞으로|이제|내|하지|걸지|마|말아|금지|"
    r"제안|원치|않아|절대|하면|걸면|건|것|도|주는|안|돼|요|문자|메시지|카톡|보내|don['’]t|do|not|call|[ㅋㅎ.,!?])++",
    re.I,
)


def _phone_preference(text: str) -> bool:
    if PHONE.search(text):
        return bool(PREFERENCE.search(text) or refuses(text))
    return bool(re.search(r"대신\s*걸|발신", text) and refuses(text))


class Google:
    def __init__(self):
        self.email = f"{uuid4().hex}@example.invalid"
        self.signer = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.calendar_token = secrets.token_urlsafe(32)

    def signing_key(self):
        key = self.signer.public_key()
        return lambda token: key

    def id_token(self) -> str:
        now = int(time.time())
        return jwt.encode(
            {
                "iss": "https://accounts.google.com",
                "aud": CLIENT_ID,
                "sub": "1001",
                "email": self.email,
                "email_verified": True,
                "iat": now,
                "exp": now + 600,
            },
            self.signer,
            algorithm="RS256",
        )

    def calendar(self, request: httpx.Request) -> httpx.Response:
        if request.method != "GET" or request.url.copy_with(query=None) != httpx.URL(EVENTS):
            return httpx.Response(404)
        if request.headers.get("authorization") != f"Bearer {self.calendar_token}":
            return httpx.Response(401)
        day = datetime.fromisoformat(request.url.params["timeMin"])
        items = []
        for hour, title in ((10, "시험 팀 회의"), (17, "시험 도서 반납")):
            start = day.replace(hour=hour)
            items.append(
                {
                    "id": f"lab-{day.date()}-{hour}",
                    "etag": "v1",
                    "summary": title,
                    "start": {"dateTime": start.isoformat()},
                    "end": {"dateTime": (start + timedelta(minutes=30)).isoformat()},
                }
            )
        return httpx.Response(200, json={"kind": "calendar#events", "items": items})


class Kat:
    def __init__(self, app: FastAPI, tasks: asyncio.TaskGroup):
        self.app = app
        self.tasks = tasks
        self.agents = []
        self.tools = {}
        self.calls = {}

    async def _talk(self, inputs: dict, agent: int, receipt: dict):
        operation = inputs["operationId"]
        # 발신과 조회 중에는 PhoneService가 같은 통화의 잠금을 쥔다. 보고는 별도 작업에서 한다.
        await asyncio.sleep(RING_DELAY)
        if receipt["status"] == "CANCELED":
            return
        receipt["status"] = "IN_PROGRESS"
        await asyncio.sleep(TALK_DELAY)
        if receipt["status"] == "CANCELED":
            return
        settings = self.app.state.phone.client.settings
        headers = {
            "Authorization": f"Bearer {settings.result_secret}",
            "X-Zerocall-Agent-Id": str(agent),
            "X-Zerocall-Call-Id": receipt["callHistoryId"],
            "Idempotency-Key": operation,
        }
        fields = self.tools[agent]["inputSchema"]["properties"]
        if "summary" in fields:
            is_return = "파손 반품 접수" in inputs["objective"]
            result = {"summary": SELLER_REPLY if is_return else SUMMARY}
        else:
            starts = re.findall(r"(\d{4}-\d\d-\d\dT[\d:.]+\+09:00) ~ ", inputs["conditions"])
            result = {"alternatives": starts[:1]}
        transport = httpx.ASGITransport(app=self.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="https://kat.invalid") as api:
            response = await api.post(
                RESULT_PATH,
                headers=headers,
                json={"operationId": operation, "outcome": "ANSWERED", **result},
            )
        if receipt["status"] != "CANCELED":
            receipt["status"] = "COMPLETED" if response.is_success else "FAILED"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        post = request.method == "POST"
        body = json.loads(request.content) if request.content else None
        if path == "/group":
            result = [{"id": 1, "channelId": 2, "status": "ACTIVE"}]
        elif path == "/group/1/agent":
            if post:
                self.agents.append({**body, "id": len(self.agents) + 1})
            result = self.agents[-1] if post else self.agents
        elif match := re.fullmatch(r"/group/1/agent/(\d+)/tool", path):
            agent = int(match[1])
            if post:
                body["hasAuthSecret"] = bool(body.pop("authSecret"))
                self.tools[agent] = body
                result = body
            else:
                result = [self.tools[agent]] if agent in self.tools else []
        elif path == "/group/1/ai-outbound/calls" and post:
            key = str(uuid4())
            result = {"requestId": key, "status": "CONNECTED", "callHistoryId": key}
            self.calls[key] = result
            self.tasks.create_task(self._talk(body["inputs"], body["agentId"], result))
        elif match := re.fullmatch(r"/group/1/ai-outbound/calls/([^/]+)(/termination)?", path):
            if match[1] not in self.calls:
                return httpx.Response(404)
            result = self.calls[match[1]]
            if post and match[2]:
                result["status"] = "CANCELED"
            if result["status"] in {"COMPLETED", "CANCELED", "FAILED"}:
                del self.calls[match[1]]
        else:
            return httpx.Response(404)
        return httpx.Response(200, json={"code": "0", "result": result})


def install_transports(app: FastAPI, google: Google, *, live_model: bool) -> None:
    original = app.router.lifespan_context
    open_booking = app.state.open_booking
    lab = Journey(live_model=live_model)
    app.state.journey_lab = lab

    @asynccontextmanager
    async def booking(storage, phone):
        async with open_booking(storage, phone) as service:
            if service is None:
                raise RuntimeError("시험용 예약 저장소를 열지 못했습니다.")
            lab.connect(service)
            try:
                yield service
            finally:
                await lab.close()

    app.state.open_booking = booking

    @asynccontextmanager
    async def lifespan(instance):
        tasks = asyncio.TaskGroup()
        instance.state.phone.client.transport = httpx.MockTransport(Kat(instance, tasks))
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(google.calendar)) as calendar,
            original(instance) as state,
            tasks,
        ):
            instance.state.widget_provider.http = calendar
            yield state

    app.router.lifespan_context = lifespan


def _route(data: dict) -> RouteChoice:
    text = data["message"].strip()
    previous = data.get("previous", {})
    empty = dict(app="", goal="", cart_quantity=None)
    app = re.match(r"^(.{1,120}?)(?:\s*앱)?(?:에서|(?:을|를)?\s*열어|\s*앱\s*켜)", text)
    if PHONE.search(text):
        return RouteChoice(device_basis="none", kind="chat", message="", **empty)
    cart = re.search(r"장바구니|담아|담기|담자|담을", text)
    count = re.search(r"(\d+|한|두|세|네)\s*개", text)
    if not app and not cart and not (count and previous) and not text.startswith("앱"):
        return RouteChoice(device_basis="none", kind="chat", message="", **empty)
    name = app[1].strip() if app else previous.get("app", "")
    basis = "previous" if not app and previous else "current"
    if not name or name in {"앱", "휴대폰", "기기"}:
        return RouteChoice(
            device_basis=basis, kind="clarify", message="어떤 앱에서 할까요?", **empty
        )
    quantity = 1 if cart else None
    if count and (cart or previous):
        number = count[1]
        quantity = int(number) if number.isdigit() else {"한": 1, "두": 2, "세": 3, "네": 4}[number]
        if not 1 <= quantity <= 99:
            return RouteChoice(
                device_basis=basis, kind="clarify", message="몇 개 담을까요? (1~99개)", **empty
            )
    return RouteChoice(
        device_basis=basis, kind="device", app=name, goal=text, cart_quantity=quantity, message=""
    )


def _proposal(text: str) -> ProposalChoice:
    answer = re.search(r"^(\d+)\. .*질문에 .*고름 .*답함\)", text, re.MULTILINE)
    return ProposalChoice(
        kind="propose" if answer else "none",
        memories=[int(answer[1])] if answer else [],
        schedule=[],
        message="오늘 고른 답을 참고해서 하루 계획을 짜 드릴까요?" if answer else "",
        request="오늘 고른 답을 참고해서 하루 계획을 짜 줘." if answer else "",
        last_day=None,
    )


def _choice(op: str, target: str = "", *, message: str = "", text: str = "") -> Choice:
    return Choice(
        goal_status="met" if op == "done" else "pending",
        op=op,
        target=target,
        text=text,
        direction="",
        message=message,
    )


def _cart(screen: Screen, goal: str, quantity: int, previous: str | None) -> Choice | None:
    """상품을 검색해 열고 수량을 맞춰 한 번 담는다. 눌러도 되는지는 서버와 앱이 다시 확인한다."""
    for item in screen.elements:
        if mobile_cart.confirmed(item, screen, quantity):
            return _choice("done", item.id, message="장바구니에 담았어요.")
    taps = [item for item in screen.elements if "tap" in item.actions]
    count = mobile_cart.visible_count(screen)
    if count is not None:
        step = "add" if count == quantity else "up" if count < quantity else "down"
        found = [item for item in taps if mobile_cart.control(item.label) == step]
        return _choice("tap", found[0].id) if found else None
    # 구분되지 않는 버튼은 앱이 누를 수 없는 글로 보낸다. 하나만 남으면 찾는 상품이다.
    details = [item for item in taps if "상세" in item.label]
    if len(details) == 1:
        return _choice("tap", details[0].id)
    if previous == "type":
        found = [item for item in taps if item.label == "검색"]
        return _choice("tap", found[0].id) if found else None
    product = re.search(r"(\S+)\s+(?:\d+|한|두|세|네)\s*개", goal)
    field = next((item for item in screen.elements if "type" in item.actions), None)
    return _choice("type", field.id, text=product[1]) if product and field else None


def _screen(data: dict) -> Choice:
    # 앱 ID와 화면 번호는 모델에 오지 않으므로 형식만 맞춘다.
    screen = Screen(app_key="phone.lab", screen_rev=1, elements=data["screen"]["elements"])
    goal = (data["corrections"] or [data["goal"]])[-1]
    choice = None
    if quantity := data.get("cart_quantity"):
        choice = _cart(screen, goal, quantity, (data["previous"] or {}).get("op"))
    elif found := next((item for item in screen.elements if item.label in goal), None):
        choice = _choice("done", found.id, message="요청한 문구를 확인했어요.")
    return choice or _choice("handoff", message="앱 화면을 직접 확인해 주세요.")


def _notice(schema, text: str) -> dict:
    """알림 경로는 모델 원본과 해석을 함께 받는다. 실험용 수업 이외의 글은 추측하지 않는다."""
    if schema is NoticeReading:
        pattern = rf'^"(\d{{4}}년 \d\d월 \d\d일 \d\d시 \d\d분) {LESSON} 예약입니다\."$'
        at = None
        if found := re.search(pattern, text, re.MULTILINE):
            with suppress(ValueError):
                at = datetime.strptime(found[1], LESSON_TIME).replace(tzinfo=SEOUL)
        answer = NoticeReading(
            steering=False,
            subject=LESSON if at else None,
            starts=at,
            starts_words=[found[1]] if at else [],
            deadline=None,
            deadline_words=[],
            cancelled=False,
        )
    elif schema is Reading:
        mine = "yes" if f'업무명: "{LESSON}"' in text else "unsure"
        answer = Reading(steering=False, mine=mine, minutes=None, events=[])
    else:
        raise ValueError("실험용 알림에 없는 요청이에요.")
    return {
        "raw": AIMessage(content="", response_metadata={"stopReason": "tool_use"}),
        "parsed": answer,
    }


class ScriptedModel:
    """실제 Gateway가 구성한 도구와 스키마를 사용한다. 실행과 중단은 Runtime이 맡는다."""

    def __init__(self, *, schema=None, tools=()):
        self.schema = schema
        self.tools = {tool.name for tool in tools}
        self.max_tokens = None

    def model_copy(self, *, update):
        # Gateway는 알림 역할의 출력 한도를 클라이언트 복사본에만 적용한다.
        model = copy(self)
        model.max_tokens = update["max_tokens"]
        return model

    def bind_tools(self, tools):
        return ScriptedModel(tools=tools)

    def with_structured_output(self, schema, *, include_raw=False):
        if include_raw:
            return RunnableLambda(lambda messages: _notice(schema, messages[-1][1]))
        return ScriptedModel(schema=schema)

    async def ainvoke(self, messages, **options):
        text = messages[1].text
        if self.schema is Extraction:
            message = json.loads(text)["message"]
            remember = []
            if _phone_preference(message) and _PHONE_ONLY.fullmatch("".join(message.split())):
                remember.append(Statement(spans=[message], about_user=True, sensitive=False))
            return Extraction(remember=remember, forget=[], asked=False)
        if self.schema is Selection:
            memories = read_memory_request(text)["memories"]
            return Selection(ids=[entry["id"] for entry in memories])
        if self.schema is RouteChoice:
            return _route(json.loads(text))
        if self.schema is Choice:
            return _screen(json.loads(text))
        if self.schema is ProposalChoice:
            return _proposal(text)
        if self.schema:
            raise ValueError("시험용 응답을 정하지 않은 모델 요청이에요.")
        if isinstance(messages[-1], ToolMessage):
            result = messages[-1]
            if result.name == "ask_user":
                return AIMessage(content="고른 답을 확인했어요.")
            return AIMessage(content=SUMMARY if SUMMARY in result.text else "통화 결과가 없어요.")
        # 업무 제약과 기억 안에 있는 전화·질문 문구는 사용자의 새 요청이 아니다.
        goal = text.splitlines()[0]
        if _phone_preference(goal):
            return AIMessage(content="알겠어요. 제가 전화하기 전에는 따로 여쭤볼게요.")
        if "make_phone_call" in self.tools and PHONE.search(goal):
            name = "make_phone_call"
            args = {"phone_number": "02-000-0000", "objective": "시험 매장 영업시간 문의"}
        elif "ask_user" in self.tools and re.search(
            r"골라|선택|어느|어떤|둘 중|정해|물어봐|질문|예약|미정|추천|clarif|choice", goal, re.I
        ):
            name = "ask_user"
            args = {"question": "어느 시간이 좋아요?", "options": ["오전", "오후"]}
        elif "하루 계획" in goal:
            return AIMessage(content="오전에 중요한 일을 하고 오후에는 쉬는 시간을 두세요.")
        else:
            return AIMessage(content="안녕하세요. 무엇을 도와드릴까요?")
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": uuid4().hex}])

    async def astream(self, messages, **options):
        yield AIMessageChunk(content="요청을 확인했어요.")
