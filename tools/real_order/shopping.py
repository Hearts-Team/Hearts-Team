"""별도 허용한 개인 QA 실행 한 번: 단품을 찾아 빈 장바구니에 한 번만 담고 다시 읽는다."""

import asyncio
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.config import OPENAI_MODEL_ID, ModelRoutes
from app.core.llm import create_openai_model
from app.core.usage import UsageTracker

from .aside import run_script
from .navigation import Stopped
from .shopping_intent import shopping_query

Note = Callable[[str], None]
_ROOT = Path(__file__).parent
_BROWSER = (
    (_ROOT / "shop_candidates.js").read_bytes() + b"\n" + (_ROOT / "shop_browser.js").read_bytes()
)
_READ = (_ROOT / "shop_read.js").read_bytes()
_UNCERTAIN = "담기 결과를 확인하지 못했어요. 다시 담지 않고 장바구니만 확인할 수 있어요."


class _Item(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    account: str = Field(pattern=r"^[a-f0-9]{64}$", repr=False)
    id: str = Field(pattern=r"^[1-9][0-9]{0,19}$", repr=False)
    title: str = Field(min_length=1, max_length=200, repr=False)
    price: int = Field(gt=0, le=99_999_999)


class _Result(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Literal[
        "login",
        "occupied",
        "changed",
        "search",
        "detail",
        "ready",
        "sent",
        "verified",
        "unknown",
        "stopped",
    ]
    item: _Item | None = None
    count: int = Field(default=0, ge=0, le=6)


async def _browser(stage: str, **options) -> _Result:
    # The read-back path does not load the click implementation at all.
    script = _READ if stage == "verify" else _READ + b"\n" + _BROWSER
    script += (
        b"\nconsole.log(request.marker + JSON.stringify(await "
        + (b"readBack()" if stage == "verify" else b"shop()")
        + b"));"
    )
    label = {"select": "검색과 단품 확인", "add": "한 개만 담기", "verify": "장바구니 다시 읽기"}[
        stage
    ]
    data = await run_script(
        f"Hearts 네이버쇼핑 {label}",
        script,
        {"stage": stage, **options},
        seconds=75 if stage == "select" else 40,
    )
    if data:
        try:
            return _Result.model_validate_json(data)
        except ValidationError:
            pass
    return _Result(status="unknown")


class NaverShopping:
    def __init__(self, api_key: str):
        self._model = create_openai_model(model_id=OPENAI_MODEL_ID, api_key=api_key)
        self._salt = secrets.token_hex(32)
        self._item: _Item | None = None
        self._permit: str | None = None
        self._closed = False
        self._requests = 0

    @property
    def attempted(self) -> bool:
        return self._item is not None

    def take_permit(self, permit: str) -> bool:
        if self._permit is None or not secrets.compare_digest(
            permit.encode(), self._permit.encode()
        ):
            return False
        self._permit = None
        return True

    def _active(self) -> None:
        if self._closed:
            raise Stopped("네이버쇼핑 확인을 중지했어요.")

    async def run(self, text: str, note: Note) -> str:
        self._active()
        if self.attempted:
            raise Stopped(_UNCERTAIN)
        # No screen, previous conversation or authentication information accompanies the request.
        # At most four route calls: < 4096 input + 1024 output tokens each, no SDK/gateway retry.
        if self._requests >= 4:
            raise Stopped("이번 실행에서 요청을 판단할 수 있는 횟수를 다 썼어요.")
        self._requests += 1
        routes = ModelRoutes.load("openai", legacy=True)
        tracker = UsageTracker(routes=routes)
        try:
            async with asyncio.timeout(25):
                query = await shopping_query(text, model=self._model, tracker=tracker)
        finally:
            usage = tracker.summary()
            if usage and usage.estimated_cost_usd is not None:
                note(f"쇼핑 요청 판단 {usage.total_requests}회, 약 ${usage.estimated_cost_usd:.6f}")
        self._active()
        if not query:
            raise Stopped(
                "네이버쇼핑에서 어떤 생활용품 한 개를 담을지 알려 주세요. 주문과 결제는 할 수 없어요."
            )
        if not usage or usage.total_requests != 1 or usage.estimated_cost_usd is None:
            raise Stopped("모델의 사용량을 확인하지 못해 검색하지 않았어요.")
        note("모바일 요청 분류에서 네이버쇼핑과 장바구니 한 개를 확인함")
        result = await _browser("select", salt=self._salt, query=query)
        self._active()
        if result.status == "login":
            raise Stopped("Aside에서 본인 네이버 계정에 로그인한 뒤 다시 요청해 주세요.")
        if result.status == "occupied":
            raise Stopped("장바구니가 비어 있지 않아 담지 않았어요. 기존 상품은 그대로 두었어요.")
        if result.status == "search":
            raise Stopped(
                "네이버쇼핑의 검색 결과에서 공식 판매처의 단품을 구별하지 못해 담지 않았어요."
            )
        if result.status == "detail":
            raise Stopped("단품의 가격과 수량, 담기 버튼을 함께 확인하지 못해 담지 않았어요.")
        item = result.item
        if (
            result.status != "ready"
            or item is None
            or not result.count
            or query not in "".join(item.title.split())
            or not item.title.isprintable()
        ):
            raise Stopped("계정과 빈 장바구니, 단품을 확인하지 못해 담지 않았어요.")
        note(
            f"빈 장바구니와 검색 결과를 대조하고 단품 후보 {result.count}개 중 상품 상세에서 한 개를 확인함"
        )
        # Mark before dispatch. Cancellation or a lost reply can never arm another click.
        if self.attempted:
            raise Stopped(_UNCERTAIN)
        self._item = item
        self._permit = secrets.token_urlsafe(32)
        note("한 번만 담도록 요청함. 이후에는 조회만 허용함")
        try:
            result = await _browser(
                "add", salt=self._salt, query=query, item=item.model_dump(), permit=self._permit
            )
        except TimeoutError:
            result = _Result(status="unknown")
        finally:
            self._permit = None
        self._active()
        if result.status in ("changed", "login", "occupied", "stopped"):
            raise Stopped(
                "계정, 상품, 빈 장바구니 또는 실행 권한이 달라져 담지 않았어요. 다시 담지 않아요."
            )
        if result.status == "sent":
            note("같은 계정과 상품을 다시 확인하고 장바구니 버튼을 한 번 누름")
        return await self.verify(note)

    async def verify(self, note: Note) -> str:
        self._active()
        item = self._item
        if item is None:
            raise Stopped("확인할 담기 요청이 없어요.")
        result = await _browser("verify", salt=self._salt, item=item.model_dump())
        self._active()
        if result.status != "verified" or result.item != item:
            raise Stopped(_UNCERTAIN)
        note("장바구니를 새로 열어 같은 계정·상품과 수량 한 개를 확인함. 주문·결제 없음")
        return (
            f"네이버쇼핑 장바구니에서 ‘{item.title}’ 한 개를 확인했어요. "
            f"상품 화면 가격은 {item.price:,}원이에요. 주문하거나 결제하지 않았어요."
        )

    async def close(self) -> None:
        self._closed = True
        self._permit = None
        self._item = None
        self._salt = ""
        await self._model.root_async_client.close()
        self._model.root_client.close()
