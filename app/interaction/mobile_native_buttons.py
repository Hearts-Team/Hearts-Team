"""네이티브 앱의 버튼이 하는 일을 적힌 글로 판정한다.

Android의 MobileAccessibilityPolicy.kt와 iPhone의 DeviceActions.swift가 먼저 거른다. 여기서는 기기의 판단이 빠졌을 때를 막는다.
버튼 문구를 바꾸면 두 기기의 필터와 테스트도 확인한다."""

import re
import unicodedata

from app.contracts.mobile_use import Element, Screen

from . import mobile_cart

_VERB = (
    "결제|송금|이체|입금|출금|납부|충전|주문|구매|구입|예약|예매|신청|가입|구독|응모|입찰|투표|후원|기부|환불|반품|"
    "교환|선물|로그인|로그아웃|탈퇴|해지|인증|승인|동의|허용|수락|서명|계약|제출|삭제|제거|초기화|등록|게시|작성|"
    "저장|전송|발송|전화|통화|공유|초대|신고|차단|설치|다운로드|업데이트|팔로우"
)
_NEXT = "걸기|넣기|받기|완료|확정|확인|진행|계속|접수|요청|시작|취소|마무리|마치기|결정"
_DO = "하기|하러가기|할게요?|할래요?|하세요|하겠습니다|합니다|해요"
# 하는 일은 한국어 버튼의 끝에 온다. '주문 많은 순'과 '구매 후기'는 보기만 한다.
_ACT = re.compile(
    rf"(?:{_VERB})(?:하기|하러|할게|할래|하세요|하겠|합니다|해요|해주|하고)|"
    rf"(?:{_VERB})(?:{_NEXT}|및.*|후(?!기).*)*(?:{_DO})?$|"
    r"(?:보내|지우|비우|버리|남기)기|(?:^|바로|지금|즉시)사기$|시키기$|"
    r"결제|송금|이체|탈퇴|동의|주문서|찜하기|^찜$|^좋아요$|알림(?:받기|켜기)$"
)
_WORDS = (
    r"pay|payment|buy|order|reorder|purchase|check ?out|subscribe|unsubscribe|sign ?(?:up|in|out)|"
    r"log ?(?:in|out)|register|join|book|reserve|send|share|post|publish|submit|delete|remove|erase|discard|"
    r"(?:clear|empty|reset|replace)(?= ?(?:all|everything|items?|cart|basket|your|the|my|them|it)(?![a-z])|$)|"
    r"install|uninstall|download|update|agree|accept|allow|approve|authori[sz]e|consent|transfer|donate|"
    r"withdraw|deposit|renew|call|save|follow|gift|refund|notify|wish ?list|"
    # 상품 칸의 "Customer favorite"은 설명일 뿐이다.
    r"favou?rites|add to favou?rite|(?<!.)(?:un)?favou?rite(?= ?button|$)"
)
_WORD = re.compile(rf"(?<![a-z])(?:{_WORDS})(?![a-z])", re.I)
_HARMLESS = re.compile(
    r"최소 ?주문(?: ?금액)?|(?<![a-z])(?:min(?:imum|[.])? order(?: amount)?|"
    r"order (?:history|status|details?|list))(?![a-z])",
    re.I,
)
_AMOUNT = re.compile(r"(?:총 ?)?([₩￦]?) ?(\d[\d,.]*) ?(원|개|건)?")
_KIND = re.compile(r"(?:버튼|button|링크|link|탭|tab)$")

# 가게나 상품 칸에 적힌 설명. 이 말만 있는 버튼이라면 하는 일로 본다.
_DESCRIPTION = re.compile(
    r"(?:예약|포장|배달|픽업|방문|매장|현장|사전|단체|첫|재|최근|누적|당일)+주문|"
    r"(?:최근|누적|공동|묶음|첫|재)+구매|(?:당일|사전|방문|최근|실시간)*예약|(?:신규|최근)등록|"
    r"(?:당일|오늘|내일|즉시|바로|빠른|해외|새벽)+발송|(?:무료|교환|반품|환불|및)*(?:교환|반품|환불)|"
    r"(?:정기)?구독|[가-힣a-z]*선물|(?:무료|방문)+설치|"
    r"(?!.*(?:본인|휴대폰|전화|메일|문자|실명|성인|계좌))[가-힣a-z]+인증|"
    r"(?:group|pre|pickup|delivery|first|recent|total|past)orders?|(?:free)?gift(?:s|set|box)?"
)
# 옵션에서는 재료를 빼 달라는 말이다. 상품 칸에 있으면 그 상품을 지우는 버튼으로 본다.
_WITHOUT = re.compile(
    r"(?!전체|모두|선택|상품|메뉴|항목|장바구니)[가-힣a-z]+제거|"
    r"remove(?!all|item|this|it$|from|selected|the|your)[a-z]+"
)
_FIGURE = re.compile(
    r"(?:최근 |누적 |월 )?(?:주문|구매|예약)(?: ?수)? ?\d[\d,.]*[만천]? ?(?:\+|건|회|번|명).*|"
    r"\d[\d,.]*[만천]?\+? ?(?:건|회|번|명)?(?:이|의)? ?(?:이상 ?)?(?:주문|구매|예약)|(?:찜|좋아요) ?\d.*|"
    r"buy \d+ get .*|save (?:up to )?[₩￦$]?\d.*|orders? \d[\d,.]*k?\+",
    re.I,
)
# 이보다 긴 글은 문장이다. 하는 일을 적은 문장은 그 말로 시작하거나 끝난다.
_CAPTION = 24
_LONG = re.compile(
    rf"(?:{_VERB})(?:{_NEXT})*(?:하기|하러가기|할게요?|할래요?|하세요)$|(?:보내|지우|비우|버리)기$"
)
_LONG_WORD = re.compile(
    rf"^(?:{_WORDS})(?![a-z])|(?<![a-z])(?:{_WORDS})[\W_]*$|"
    r"(?<![a-z])by (?:tapping|clicking|pressing|continuing|proceeding)(?![a-z])",
    re.I,
)

# 옵션처럼 고르는 칸이라도 동의나 정기 결제는 고르지 않는다.
_CONSENT = re.compile(
    r"동의|약관|수신|구독|정기|자동|결제|"
    r"(?<![a-z])(?:agree|consent|terms|subscri[a-z]*|(?:auto)?pay(?:ment)?)(?![a-z])",
    re.I,
)
# 옵션의 지금 상태와 묶음 제목. 기기가 context에 적는다.
STATE = re.compile(r"(선택됨|선택 안 됨)(?: · (.*))?")


def _letters(text: str) -> str:
    return _KIND.sub("", "".join(c for c in _AMOUNT.sub("", text).lower() if c.isalpha()))


def _acts(text: str) -> bool:
    rest = _HARMLESS.sub(" ", text)
    return bool(_ACT.search(_letters(rest)) or _WORD.search(rest))


def _asks(text: str, option: bool = False) -> bool:
    """가게, 상품, 옵션의 칸에 적힌 글 하나가 누르면 하는 일인지."""
    letters = _letters(text)
    if _FIGURE.fullmatch(text) or _DESCRIPTION.fullmatch(letters):
        return False
    if option and _WITHOUT.fullmatch(letters):
        return False
    if len(letters) <= _CAPTION:
        return _acts(text)
    return bool(_LONG.search(letters) or _LONG_WORD.search(text))


def _parts(text: str) -> list[str]:
    return [part for part in unicodedata.normalize("NFKC", text).split(" · ") if _letters(part)]


# 담기나 장바구니 보기로 확인되지 않으면 '비우고 담기'나 '장바구니 교체'일 수 있다.
_CART_WORD = re.compile(r"(?<![a-z])(?:cart|basket)(?![a-z])|장바구니|담기", re.I)


def _cut(label: str) -> bool:
    """이름이 길면 기기가 UTF-16 100자에서 자르고, 들어가지 않은 글은 context에 이어 적는다."""
    return len(label.encode("utf-16-le")) >= 198


def row_commits(context: str) -> bool:
    """같은 줄에만 적힌 결제나 주문 확정도 동작으로 본다. 최소 주문 금액은 제외한다."""
    return any(map(_acts, _parts(context)))


def commits(element: Element) -> bool:
    """결제, 삭제, 전송처럼 되돌리기 어렵거나 밖에 영향을 주는 버튼인지 본다."""
    label, context = element.label, element.context or ""
    parts = _parts(label)
    if STATE.fullmatch(context):
        # 숫자만 읽히면 무엇을 켜는지 모른다. 찜 버튼은 찜한 사람 수만 읽히기도 한다.
        return not any(c.isalpha() for c in label) or any(
            _CONSENT.search(part) or _asks(part, option=True) for part in parts
        )
    if _cut(label):
        parts = _parts(label + context)
    elif len(parts) >= 3:
        parts += _parts(context)
    elif control(label) is None and _CART_WORD.search(label):
        return True
    return any(map(_asks if len(parts) >= 3 else _acts, parts))


_EMPTYING = re.compile(
    # 이미 담은 것이 지워진다는 말. 한 문장 안에서만 본다.
    r"(?=[^.?!]*(?:장바구니|(?:이전|기존|이미|먼저|다른 ?가게)[^.?!]*(?:담|메뉴|상품)|"
    r"(?<![a-z])(?:cart|basket)(?![a-z])))"
    r"[^.?!]*(?:삭제|제거|초기화|교체|비[우운울움워웁]|지[우운울워웁]|사라[지져집]|"
    r"empt(?:y|ied)|clear|delet|remov|replac|discard)|"
    # 비우고 담는다는 말
    r"(?:비[우운워]|지[우운워]|삭제|초기화)[가-힣 ]{0,8}담[을기으겠아]|새로 ?담[을기으겠아]|"
    r"담[을기으아][^.?!]{0,16}(?:비워[지집져]|지워[지집져]|(?:삭제|초기화)[되됩돼]|사라[지집져])|"
    # 계속하면 지워진다는 말. 무엇이 지워지는지는 앞 문장에 있을 수 있다.
    r"(?:계속|진행|추가|변경|이동|확인)[가-힣 ]{0,6}(?:면|시|경우)[^.?!]{0,16}"
    r"(?:비워[지집져]|지워[지집져]|(?:삭제|초기화)[되됩돼]|사라[지집져])|"
    r"(?<![a-z])(?:continu|proceed)[a-z]*[^.?!]{0,60}(?:empt(?:y|ied)|clear|delet|remov|replac|discard)|"
    # 다른 가게의 것이 담겨 있어 함께 담을 수 없다는 말
    r"(?:같은|한|동일한?) ?(?:가게|매장|식당)[^.?!]{0,12}만 ?담|"
    r"다른 ?(?:가게|매장|식당)[^.?!]{0,12}담(?:겨|긴|은)|"
    r"다른 ?(?:가게|매장|식당)의? ?(?:메뉴|상품|음식)[이가은는]? ?(?:이미 ?)?(?:있|들어)|"
    r"(?:start|new|another) (?:a )?(?:new )?(?:cart|basket)(?![a-z])|"
    r"(?=[^.?!]*(?:cart|basket|items?|menus?)(?![a-z]))"
    r"[^.?!]*(?:another|different) (?:store|restaurant|shop)",
    re.I,
)
_LEAVE = re.compile(
    r"뒤로(?:가기)?|이전(?:화면|으로)?|(?:팝업|창)?닫기|취소|나중에(?:하기)?|"
    r"back|goback|navigateup|close(?:sheet)?|cancel|dismiss|[x×✕✖]"
)


def empties_cart(target: Element, screen: Screen) -> bool:
    """담으면 기존 장바구니가 비워진다는 물음에서는 버튼 이름과 관계없이 취소와 닫기만 누른다."""
    if _LEAVE.fullmatch("".join(target.label.lower().split())):
        return False
    texts = (f"{e.label} {e.context or ''}" for e in screen.elements if e.role != "button")
    name = target.label + (target.context or "" if _cut(target.label) else "")
    return any(map(_EMPTYING.search, (name, *texts)))


def control(label: str) -> str | None:
    """담기와 장바구니 보기 버튼에는 금액이나 개수가 함께 적혀 있어도 된다."""
    if kind := mobile_cart.control(label):
        return kind
    kind = mobile_cart.control(re.sub(r"[·()]", "", _AMOUNT.sub("", label)))
    return kind if kind in ("add", "view") else None


def in_cart(screen: Screen) -> int:
    """장바구니 버튼에 적힌 개수. 버튼이나 숫자가 없으면 0이다."""
    numbers = (
        int(number)
        for e in screen.elements
        if control(e.label) == "view"
        for sign, number, unit in _AMOUNT.findall(e.label)
        if not sign and unit != "원" and number.isdecimal()
    )
    return max(numbers, default=0)


# 기기는 이웃한 글을 이어 붙인다. 상품 이름 뒤에 온 수량도 읽는다.
_QUANTITY = re.compile(
    r"(?:^| · )(?:수량|quantity|qty)(?: ?[:：]| ·)? ?(\d+)(?: ?개)?(?= · |$)", re.I
)


def counts(elements: list[Element]) -> set[int]:
    """항목에 적힌 수량. 담기 버튼에 적힌 개수도 수량이다."""
    found = set()
    for element in elements:
        # 고르는 칸의 숫자는 찜한 사람 수나 옵션의 이름이다.
        if STATE.fullmatch(element.context or ""):
            continue
        found |= {int(number) for number in _QUANTITY.findall(element.label)}
        if match := re.fullmatch(r"(\d+) ?개|(\d{1,3})", element.label.strip()):
            found.add(int(match[1] or match[2]))
        elif control(element.label) == "add":
            for sign, number, unit in _AMOUNT.findall(element.label):
                value = int(re.sub(r"\D", "", number))
                # 단위가 없는 천 이상의 수는 금액이다.
                if unit in ("개", "건") or not (sign or unit) and value < 1000:
                    found.add(value)
    return found
