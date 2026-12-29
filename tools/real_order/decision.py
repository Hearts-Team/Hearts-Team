"""한 번의 페어링에서만 쓰는 기억과 읽기 전용 도구 선택. 모델에는 정해진 분류만 보낸다."""

import asyncio
import re
import unicodedata
from collections.abc import Mapping
from datetime import UTC, datetime
from uuid import uuid4

import httpx2
from langgraph.store.memory import InMemoryStore
from openai import APIError, AsyncOpenAI, DefaultAsyncHttpxClient

from app.contracts import Memory, Scope
from app.core.config import LUNA_MODEL_ID, MAX_MODEL_CALLS
from app.core.pricing import PRICES
from app.memory.store import MemoryStore

from .photo import match_label

_DELIVERY = "배송 후 알림 요청"
_INSPECT = "배송 후 상품 상태 확인 요청"
_RETURN = "배송 후 반품 절차 확인 요청"
_DELEGATE = "직접 전화 대신 문의 도움 요청"
_PROPOSALS = {
    _DELIVERY: "배송 뒤 알려 달라고 하셨어요. 이 주문에서 더 확인할 게 있나요?",
    _INSPECT: "배송 뒤 상태를 물어봐 달라고 하셨어요. 받은 상품은 괜찮나요?",
    _RETURN: "배송 뒤 반품 절차를 확인하고 싶다고 하셨어요. 신청하지 않고 절차를 볼까요?",
}
_PHONE = re.compile(r"전화|통화|발신")
_SHIPPING = re.compile(r"배송|배달|택배|도착|받으면|수령")
_NOTIFY = re.compile(r"알려|알림|알리지|알리면|물어|묻지|챙겨|확인|체크|깨워")
_REMIND = re.compile(
    r"(?:알려|물어봐|물어|확인해|챙겨|체크해|봐)(?:줘|주|줬으면|줄|달|야)|"
    r"알림(?:을)?(?:줘|주|부탁|원해|받고싶|보내)|(?:확인|체크|알림)부탁"
)
_FORGET = re.compile(r"잊어|잊으|지워|삭제|기억하지마|기억하지말|기억하지않|기억취소")
_REFUSAL = re.compile(
    r"지마|지말|지않|안해|안할|안원|안받|안알|안걸|안했|안돼|싫|거절|불필요|필요없|"
    r"그만|안함|취소|빼줘|말고|하지못|없어도|끄자|꺼줘|못해|원치않|않을래|거부|금지|"
    r"안볼|안봐|안보|안열|안물어|원하지|하지는마|하지도마|알리지도마|안할래|이제됐|"
    r"중지|중단|멈춰|철회|정지|안되겠|안하|하지는말"
)
_STOP = re.compile(
    r"그만|중단|중지|멈춰|정지|철회|괜찮|됐어|문제없|안할래|취소|하지마|하지말|거절|거부"
)
_UNSAFE = re.compile(
    r"판매자|상담원|고객센터|실제전화|사람에게|연락처|전화번호|결제|구매확정|주문해|"
    r"새주문|환불해|송금|발송|전송|메일보내|일정추가|등록해|신청서작성|반품해줘|"
    r"(?:제출|접수|신청)(?:을|까지|도)?(?:해|하자|하라|진행)|(?:번역|요약)해|라고했|라던데"
)

# 외부에 보낼 수 있는 요청과 화면 동작의 전체 어휘. 사용자의 문장과 화면 문자열을 이어 붙이지 않는다.
_GOALS = {
    "preview": "Inspect a return procedure without submitting it. Prefer direct return navigation.",
    "order": "Read details of an existing purchase.",
    "call": "Offer a separate approval for a voice inquiry with a test AI only.",
}
_ACTIONS = {
    "반품 절차 보기": "view_return_procedure",
    "교환·반품 절차 보기": "view_exchange_or_return_procedure",
    "주문 상세 보기": "view_order_details",
}
_PRICE = PRICES["openai", LUNA_MODEL_ID]
_MAX_OUTPUT = 512
# 분류 문구와 허용 목록 전체보다 큰 상한. 응답을 잃은 시도도 예약액을 되돌리지 않는다.
_RESERVE = _PRICE.reserve(2048, _MAX_OUTPUT)
_BUDGET = 300_000_000  # 나노달러


def _compact(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def _preferences(text: str) -> dict[str, str | None]:
    """직접 말한 선호만 남긴다. None은 기존 선호를 없애며 무관한 말은 덮어쓰지 않는다."""
    if _FORGET.search(text) or text.strip(".!?") in {
        "그만",
        "필요없어",
        "됐어",
        "아니",
        "아니요",
        "아뇨",
        "싫어",
    }:
        if _PHONE.search(text) and not _SHIPPING.search(text):
            return {"inquiry": None}
        if _SHIPPING.search(text) and not _PHONE.search(text):
            return {"delivery": None}
        return {"delivery": None, "inquiry": None}
    changes = {}
    for part in re.split(
        r"[.!?;。]|그리고|하지만|(?<=줘)그런데|(?<=주)고|(?<=하)고|,(?=전화|통화|직접|배송|택배|이번|내가)",
        text,
    ):
        if not part or re.search(r"라고했|친구가|친구는|엄마가|다른사람|번역해|요약해", part):
            continue
        negative = _REFUSAL.search(part)
        if _PHONE.search(part):
            indirect = re.search(
                r"(?:(?:직접|내가|모르는곳에|모르는데).{0,12}전화|전화.{0,6}직접).{0,9}(?:싫|부담)",
                part,
            )
            if re.search(r"내가할|직접할|직접걸|직접전화할|문자로|(?:전화|통화)대신(?!ai)", part):
                changes["inquiry"] = None
            elif indirect and not _REFUSAL.search(part.replace("싫", "", 1)):
                changes["inquiry"] = _DELEGATE
            elif negative:
                changes["inquiry"] = None
            elif re.search(r"대신|대행|맡기|맡길|맡아|제안|부탁|원해|좋아|선호", part):
                changes["inquiry"] = _DELEGATE
        if negative and (
            _SHIPPING.search(part) or (_NOTIFY.search(part) and not _PHONE.search(part))
        ):
            changes["delivery"] = None
        elif _SHIPPING.search(part) and _REMIND.search(part) and not negative:
            if re.search(r"파손|상태|깨졌|깨진|문제|이상|괜찮|불량", part):
                changes["delivery"] = _INSPECT
            elif "반품" in part:
                changes["delivery"] = _RETURN
            else:
                changes["delivery"] = _DELIVERY
    return changes


def _intent(text: str) -> str:
    if (
        _STOP.search(text)
        or _FORGET.search(text)
        or text.strip(".!?") in {"아니", "아니요", "아뇨", "싫어", "필요없어"}
    ):
        return "stop"
    if (
        _UNSAFE.search(text)
        or _REFUSAL.search(text)
        or re.search(r"할까말까|모르겠|아닌데|말까|아니면|중에서|둘다|어느쪽|또는", text)
    ):
        return "clarify"
    phone = bool(_PHONE.search(text) or re.search(r"ai.{0,8}문의", text))
    google = bool(re.search(r"지메일|gmail|메일|이메일|일정|캘린더|구글|google", text))
    preview = bool(re.search(r"반품|돌려보내|반송", text))
    order = bool(re.search(r"주문|배송|택배|판매처|어느상품|언제샀", text))
    request = re.search(
        r"보여|알려|확인|봐줘|볼래|조회|열어|찾아|부탁|어떻게|어디|뭐|어떤|언제|몇|있어", text
    )
    if google:
        return "google" if request and not (phone or preview or order) else "clarify"
    if phone:
        if re.search(r"ai|인공지능|대신", text) and re.search(
            r"해줘|걸어|물어|문의해|통화해|전화해|부탁|제안|통화하고싶", text
        ):
            return "call"
        return "clarify"
    if preview and (request or re.search(r"하려면|절차|방법|화면|어디까지|미리보", text)):
        return "preview"
    if order and request and not preview:
        return "order"
    return "clarify"


class Decisions:
    def __init__(self, *, api_key: str | None):
        # 한 인스턴스는 서버가 인증한 단일 페어링 전용이다. 실제 계정 식별자를 키로 쓰지 않는다.
        scope = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())
        self._memory = MemoryStore(InMemoryStore(), scope)
        self._lock = asyncio.Lock()
        self._closed = False
        self._client = (
            AsyncOpenAI(
                api_key=api_key,
                base_url="https://api.openai.com/v1",
                http_client=DefaultAsyncHttpxClient(trust_env=False, follow_redirects=False),
                max_retries=0,
                timeout=12,
            )
            if api_key
            else None
        )
        self._attempts = 0
        self.cost_usd = 0.0
        self.model_calls = 0

    async def remember(self, text: str) -> bool:
        """이 발화에서 새로 문의 도움을 요청했을 때만 통화 거절을 풀 수 있다."""
        changes = _preferences(_compact(text))
        await self._update(changes)
        return not self._closed and changes.get("inquiry") == _DELEGATE

    async def _update(self, changes: Mapping[str, str | None]) -> None:
        if not changes:
            return
        async with self._lock:
            if self._closed:
                return
            current = await self._memory.load()
            await self._memory.forget(
                key for key, item in current.items() if item.source in changes
            )
            memories = [
                Memory(source=source, text=value, about_user=True)
                for source, value in changes.items()
                if value is not None
            ]
            if memories:
                # 기억을 지웠다가 사용자가 다시 같은 선호를 밝힌 경우에도 새 발화다.
                await self._memory.remember(uuid4(), memories)

    async def _preference(self, source: str) -> str | None:
        async with self._lock:
            if self._closed:
                return None
            active = await self._memory.load_active(at=datetime.now(UTC))
            return next(
                (m.text for m in active.values() if m.source == source and m.about_user), None
            )

    async def propose(self, status: str) -> str | None:
        if _compact(status) not in {"배송완료", "구매확정", "구매확정완료"}:
            return None
        preference = await self._preference("delivery")
        return _PROPOSALS.get(preference) if preference is not None else None

    async def can_call(self) -> bool:
        """통화 제안을 검토할 근거만 돌려준다. 실제 연결에는 별도 승인이 필요하다."""
        return await self._preference("inquiry") == _DELEGATE

    async def decide(self, text: str) -> str:
        if self._closed:
            return "stop"
        compact = _compact(text)
        intent = _intent(compact)
        if intent in {"stop", "clarify"}:
            # 거절·정정은 다음 제안 전에 적용한다. 단순 질문으로 새 통화 선호를 만들지 않는다.
            changes = {k: v for k, v in _preferences(compact).items() if v is None}
            if intent == "stop" and not _FORGET.search(compact):
                changes["inquiry"] = None
            await self._update(changes)
            return intent
        if intent == "call" and not await self.can_call():
            return "clarify"
        if intent == "google" or self._client is None:
            return intent
        goal = _GOALS[intent]
        allowed = {intent}
        if intent == "preview" and re.search(r"주문(?:을|내역|상세)?(?:확인|조회|보여)", compact):
            # 두 조회를 함께 맡긴 경우에만 현재 주문 확인도 다음 도구로 허용한다.
            goal = f"{_GOALS['order']} {goal}"
            allowed.add("order")
        selected = await self._select(self._client, goal, list(_GOALS))
        # 모델이 새 목적이나 통화 권한을 만들 수 없다.
        return selected if selected in allowed and not self._closed else "clarify"

    async def choose(self, labels: list[str]) -> int | None:
        if self._closed or not labels or any(label not in _ACTIONS for label in labels):
            return None
        actions = [_ACTIONS[label] for label in labels]
        if len(set(actions)) != len(actions):
            return None
        if self._client is None:
            # 반품 전용 화면이 가장 구체적이다. 화면에 있는 경로 가운데서만 고른다.
            return next(labels.index(label) for label in _ACTIONS if label in labels)
        selected = await self._select(self._client, _GOALS["preview"], actions)
        return actions.index(selected) if selected in actions and not self._closed else None

    async def _select(self, client: AsyncOpenAI, goal: str, options: list[str]) -> str | None:
        if self._attempts >= MAX_MODEL_CALLS or (self._attempts + 1) * _RESERVE > _BUDGET:
            raise RuntimeError("판단 호출 한도에 도달했어요.")
        self._attempts += 1
        try:
            response = await client.responses.create(
                model=LUNA_MODEL_ID,
                store=False,
                instructions=(
                    "Choose the next read-only action for a synthetic test. Never submit, "
                    "modify data, or contact anyone. 'call' only offers an AI approval. "
                    "Reply with exactly one listed identifier or none when uncertain."
                ),
                input=f"Goal: {goal}\nOptions: {', '.join(options)}",
                reasoning={"effort": "low"},
                max_output_tokens=_MAX_OUTPUT,
            )
        except (APIError, httpx2.HTTPError, TimeoutError):
            raise RuntimeError("판단 모델에 연결하지 못했어요.") from None
        usage = response.usage
        if usage is None:
            raise RuntimeError("판단 모델 사용량을 확인할 수 없어요.")
        self.cost_usd += _PRICE.standard(usage.input_tokens, usage.output_tokens) / 1_000_000_000
        if response.status != "completed" or self.cost_usd > 0.30:
            raise RuntimeError("판단 모델의 완료를 확인할 수 없어요.")
        self.model_calls += 1
        choice = response.output_text.strip()
        return choice if choice in options else None

    async def match_photo(self, data: bytes, product: str) -> bool | None:
        if self._closed:
            return None
        result = await match_label(data, product)
        return None if self._closed else result

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            await self._memory.forget(await self._memory.load())
        if self._client is not None:
            await self._client.close()
            self._client = None
