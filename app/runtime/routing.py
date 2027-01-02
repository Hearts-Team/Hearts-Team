"""사용자 요청과 이미 실행한 단계만으로 판단 역할을 고른다. 분류용 추론은 없다."""

import operator
import re

from langchain_core.messages import AIMessage, BaseMessage

from app.core.config import OPENAI_MODEL_ID, ModelRole, ModelRoutes

from .state import AgentState

_DEEP = re.compile(
    r"심층|깊이\s*있게|상세히\s*분석|(?:분석|비교)\s*(?:해|부탁|하|좀)|비교\s*분석|"
    r"장단점|종합해|우선순위|최적화|단계별|\b(?:analy[sz]e|deep dive|compare)\b",
    re.I,
)
_PHONE = re.compile(
    r"전화(?!번호|기|면)|통화(?!량|정책)|발신|\b(?:phone call|call (?:the|my|a))\b", re.I
)
_LOOKUP = re.compile(
    r"일정|회의|검색|조회|찾아|확인해|열어|브라우저|https?://|\b(?:search|look up|schedule)\b",
    re.I,
)
_MULTIPLE = re.compile(
    r"각각|(?:비교|분석)\s*표|"
    r"(?:알려|정리해|찾아|확인해|보여)\s*주?고.+(?:알려|정리|찾아|확인|보여|추천)|"
    r"[월화수목금토일]요일(?:과|하고|,)\s*[월화수목금토일]요일|"
    r",[^,\n]+,[^,\n]+(?:정리|알려|표로)"
)
_CONDITION = re.compile(
    r"이하|이상|이내|미만|초과|무료\s*배송|주차\s*가능|제외|포함|"
    r"(?<!\d)(?:[2-9]|[1-9]\d+|두|세|네|다섯)\s*(?:개(?!월)|곳|건|가지)"
    r"(?!\s*(?:이하|이상|이내|미만|초과))"
)
_CORRECTION = re.compile(
    r"(?:예산|가격|상한|수량|인원|조건|기간|시간|날짜).*(?:정정|수정|바꿔|변경)"
)
_CHANGE = re.compile(
    r"(?:예약|결제|구매|송금|발송|전송|삭제|등록|취소|저장|발신|전화)(?:을|를)?\s*(?:해|하|부탁)|"
    r"(?:보내|담아)\s*줘"
)


def _complex_request(goal: str) -> bool:
    return bool(_DEEP.search(goal) or _MULTIPLE.search(goal) or len(_CONDITION.findall(goal)) >= 2)


def should_check_goal(
    routes: ModelRoutes | None, role: ModelRole, goal: str, state: AgentState
) -> bool:
    """이미 선택한 일반 대화의 판단에만 적용한다. 재시도 횟수는 복잡도의 근거가 아니다."""
    if (
        not routes
        or not routes.uses_openai(role)
        or routes.select(role) != OPENAI_MODEL_ID
        or role not in (ModelRole.AGENT, ModelRole.REASON, ModelRole.SYNTHESIZE)
        or _CHANGE.search(goal)
        or state.get("requested")
        or state.get("attempts")
        or state.get("pending_result")
        or state.get("approval")
        or state.get("clarification")
    ):
        return False
    if _complex_request(goal) or any(step["after"] for step in state.get("plan", ())):
        return True
    # 연결된 대화에서 명시적으로 조건을 고친 경우에만 이전 사용자 요청도 본다.
    return bool(_CORRECTION.search(goal)) and any(
        m["role"] == "user" and not _CHANGE.search(m["text"]) and _complex_request(m["text"])
        for m in state.get("recent_messages", ())
    )


def calculate(goal: str) -> tuple[str, str] | None:
    """정수 두 개와 연산자 하나만 허용한다. 답과 원래 연산자를 돌려준다."""
    match = re.fullmatch(r"([0-9]{1,12})\s*([+*×-])\s*([0-9]{1,12})\s*(?:=\s*)?\??", goal.strip())
    if not match:
        return None
    operations = {"+": operator.add, "-": operator.sub, "*": operator.mul, "×": operator.mul}
    left, op, right = match.groups()
    return str(operations[op](int(left), int(right))), op


def greeting_reply(goal: str) -> str | None:
    """다른 말이 섞이지 않은 인사나 감사 한마디만 받는다."""
    match goal.strip().rstrip(".!~"):
        case "안녕하세요" | "안녕하십니까":
            return "안녕하세요! 무엇을 도와드릴까요?"
        case "반가워요":
            return "저도 반가워요!"
        case "감사합니다" | "고마워요" | "고맙습니다":
            return "천만에요!"
    return None


def next_turn(
    routes: ModelRoutes | None, goal: str, state: AgentState, *, executed_tools: int
) -> tuple[ModelRole, int | None]:
    """첫 Terra 판단의 위치를 고정한다. 재개·추가 조회 시에도 낮은 단계로 돌아가지 않는다."""
    if not routes or not routes.automatic:
        return ModelRole.AGENT, None
    if (start := state.get("terra_from")) is not None:
        return ModelRole.SYNTHESIZE, start

    # 모델이 제안한 개수에는 보류한 호출, 인자 오류, 추가 질문도 들어간다.
    if executed_tools >= 2 or state.get("requested"):
        role = ModelRole.SYNTHESIZE
    elif _DEEP.search(goal):
        role = ModelRole.REASON
    elif _PHONE.search(goal):
        role = ModelRole.PHONE_DRAFT
    elif executed_tools:
        # 추가 도구를 선택할 수 있다. 결과가 온 뒤에도 도구 명세는 유지한다.
        role = ModelRole.ANSWER
    elif state.get("question_count") or _LOOKUP.search(goal):
        role = ModelRole.TOOL_SELECT
    else:
        role = ModelRole.CHAT
    return role, state["model_calls"] if routes.select(role) == OPENAI_MODEL_ID else None


def history_for_turn(messages: list[BaseMessage], terra_from: int | None) -> list[BaseMessage]:
    """전환 전 모델의 암호화 추론과 응답 ID를 전송하지 않는다. 도구 호출 ID와 결과는 보존한다."""
    if not terra_from:
        return messages
    history = []
    for message in messages:
        if terra_from and isinstance(message, AIMessage):
            message = AIMessage(content=message.text, tool_calls=message.tool_calls)
            terra_from -= 1
        history.append(message)
    return history
