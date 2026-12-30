"""알림의 글을 모델에 보내기 전에, 보낼 필요가 없는 글을 거르고 필요 없는 것을 지운다."""

import re
import unicodedata
from collections.abc import Iterator
from datetime import datetime

from .notice_times import confirm, states_day

# 앱은 1,000자까지 보낸다. '…'나 '㈜'처럼 여러 글자로 풀리는 기호가 있어 그보다 넉넉하게 둔다.
MAX_PLAIN = 2000

_BULLET = re.compile("[①-⒛⓪-⓿❶-➓]")
# 통신사가 맨 앞에 붙이는 표시. 광고 표시는 그 뒤에 온다.
_RELAYED = re.compile(r"^\s*\[[^\]]{1,10}발신\]\s*")
_AD = re.compile(r"[(\[]\s*광고\s*[)\]]")
_AUTH = re.compile(
    r"인증|본인\s*확인|(?:보안|로그인|승인)\s*(?:코드|번호)|확인\s*번호|(?<![a-z])otp(?![a-z])"
    r"|(?:verification|security|login|access)\s+code|passcode",
    re.I,
)
# 본인확인이나 예약 확인번호는 진짜 예약 안내에도 적힌다. 이름으로 일정에 이을 때는 인증 값을 보내는 글만 뺀다.
_SENDS_CODE = re.compile(
    r"인증\s*(?:번호|코드|키|문자)|본인\s*인증|(?:보안|로그인|일회용)\s*(?:코드|번호|암호)"
    r"|(?<![a-z])otp(?![a-z])|(?:verification|security|login|access)\s+code|passcode",
    re.I,
)
# 인증 문자에 적히는 값. 번호와 금액을 지운 글에서 찾는다. 날짜, 시각, 연도, 호실은 아니다.
_CODE = re.compile(
    r"(?<!\d)(?<!\d[:/.-])(?!20\d{6}(?!\d)|20[23]\d(?!\d))"
    r"(?:\d{4,8}|\d{3}[- ]\d{3})(?!\d|[:/.-]\d|\s*(?:년|호(?![가-힣])))"
)
# "인증번호 [G7K2QX]"나 "인증번호 12 34 56"처럼 글자가 섞이거나 띄어 쓴 값. 예약번호와 모양이 같아, 이름이
# 바로 옆에 있을 때만 인증 값으로 본다. "10am"은 시각이고 "10-15분"은 기간이다.
_MIXED = r"(?!\d{1,2}[ap]m(?![a-z0-9]))(?=[a-z]*\d)(?=\d*[a-z])[a-z0-9]{4,10}(?![a-z0-9])"
_SPACED = r"(?=(?:\D?\d){4})\d{1,2}(?:[ -]\d{1,2}){1,7}(?!\d|\s*[월일시분초자회개번]|[:/.]\d)"
_CODE_NAME = (
    r"(?:(?:인증|보안|로그인|승인|일회용)\s*(?:번호|코드|키|암호)"
    r"|(?<![a-z])otp(?![a-z])(?:\s*(?:번호|코드))?"
    r"|(?:verification|security|login|access)\s+code|passcode)"
)
_JOIN = r"""[\s은는이가을를:=()\[\]{}<>"'“”‘’]*(?:is\s+)?"""
_SPELLED_CODE = re.compile(
    rf"{_CODE_NAME}(?:\s*(?:입력|안내))?{_JOIN}(?:{_MIXED}|{_SPACED})"
    rf"|(?<![a-z0-9]){_MIXED}[)\]\"'”’]*\s*(?:[은는이가]|is)\s*(?:\S+\s+){{0,3}}?{_CODE_NAME}",
    re.I,
)
_PASSWORD = re.compile(
    r"((?:비밀\s*번호|비번|암호|패스워드|핀\s*번호|(?:확인|접속|출입|입장)\s*코드|password|passwd"
    r"|(?<![a-z])(?:pin|p/?w)(?![a-z])(?:\s*(?:번호|코드|number|code))?"
    rf"|확인\s*번호(?={_JOIN}{_MIXED})){_JOIN})"
    # 바꿔야 하는 날짜는 값이 아니다.
    r"(?!20\d\d[-./년]|(?:0?[1-9]|1[0-2])[-./](?:0?[1-9]|[12]\d|3[01])(?![\d-]))"
    r"[a-z0-9*#!@$%^&~_+=?-]{3,}",
    re.I,
)
# 날짜나 시각, 기한을 말하는 표현이 하나도 없으면 읽을 것이 없다.
_WHEN = re.compile(
    r"\d\s*시|\d:\d\d|20\d{6}|\d\s*[ap]m|\d\s*[월일]|\d\s*[/.-]\s*\d|(?:이번|다음)\s*[주달]"
    r"|오늘|금일|당일|내일|명일|익일|모레|글피|요일|정오|자정|월말|말일|연말|이달|까지|마감|기한"
    r"|연내|금년|올해\s*(?:안|내|중|말)|(?<![a-z\d])d\s*[-–]\s*(?:\d|day)"
    r"|(?:하루|이틀|사흘|나흘|일주일|열흘)\s*(?:(?:밖에\s*(?:안\s*)?)?남|앞으로|전(?:입니다|이에요))",
    re.I,
)

_MAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_LINK = re.compile(
    r"(?:https?://|www\.)\S+"
    r"|[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|kr|io|me|ly|gl|co|to|app|link|shop|site|info|be)"
    r"(?![a-z])(?:/\S*)?",
    re.I,
)
_PHONE = re.compile(
    r"(?<!\d)(?:(?:\+82[\s-]*\d{1,2}|\(?0\d{1,3}\)?)\s*-?\s*\d{3,4}\s*[-\s]\s*\d{4}"
    r"|1[568]\d\d\s*[-\s]\s*\d{4}|\d{4}(?:\s\d{4}){3})(?!\d)"
)
# 전화번호, 계좌번호, 주민등록번호처럼 일곱 자리 넘게 이어진 수. 2030.12.31, 20301231, 12.29-12.31은
# 날짜이고 14:00-15:00은 시각이다.
_DIGITS = re.compile(
    r"(?<!\d)(?<!\d[:.-])"
    r"(?!20\d\d[-.]\d{1,2}[-.]\d{1,2}(?!\d)|20\d{6}(?!\d)|\d{1,2}\.\d{1,2}\.?-\d{1,2}\.\d{1,2}(?!\d))"
    r"\+?\d(?:[-.]?\d){6,}"
)
# "14:00 원장님", "12/31 원서 접수"의 숫자는 금액이 아니다.
_MONEY = re.compile(r"(?<!\d)(?<!\d[:/.,-])(?!20\d{6}(?!\d))\d[\d,]*(?:\s*만)?\s*원(?![장서데])")
# 한국 이름은 대개 세 글자다. '홍길동님', '홍길동 고객님'만 지우고 '원장님' 같은 말은 남긴다.
_NAME = re.compile(
    r"(?<![가-힣\d])(?!오늘|말일|월말|연말|이달|주말|금일|당일|내일|명일|익일|모레|글피|[월화수목금토일]요일|오전|오후|새벽|아침|저녁"
    r"|정오|자정|[가-힣]시에)[가-힣]{3}(?:\s*님|씨(?![가-힣])|\s+(?=(?:고객|회원|환자)님))"
)
# 놓치면 한 번 더 알릴 뿐이지만 잘못 보면 진짜 충돌을 잃는다. "취소하셨다면"이나 "취소 완료 시"처럼 이어지는
# 말은 빼고, "취소되었습니다", "취소 완료", "예약 상태: 취소"처럼 끝맺은 말만 본다.
_CANCELLED = re.compile(
    r"취소(?:가|를)?\s*(?:정상(?:적으로)?\s*)?(?:(?:처리|접수|신청|요청)(?:가|이)?\s*)?"
    r"(?:(?:완료|확정|처리)\s*)?"
    r"(?:(?:되었|됐|되셨|하였|했|하셨|(?:해|하여)\s*드렸)(?:습니다|어요|음(?!에)|으니|사오니)(?!\s*\?)"
    r"|(?:완료|확정|됨)(?=[^\S\n]*(?:$|\n|[^\s\w?]|\d{1,2}\s*[/.월]|안내)))"
    # 예약의 상태가 취소이거나 글의 머리말인 표기. "취소 → 확정"이나 고르는 목록, 취소 방법 안내는 아니다.
    r"|(?:예약|진행|신청|접수)\s*(?:상태|현황)\s*(?:[:=]\s*)?취소(?![\s\S]{0,20}(?:확정|변경|대기|가능))"
    r"(?=[^\S\n]*(?:$|\n|[.!()\[\]]))"
    r"|^\s*(?:\[[^\]\n]{1,10}발신\]\s*)?[\[(<]\s*예약\s*취소\s*[\])>]"
    r"(?!\s*(?:[\[(<는은시]|하시|버튼|전날|요청|불가|문의|[^\n]{0,8}(?:안내|규정|정책|수수료|방법)))"
    r"|취소(?:된\s*(?:예약|일정|건|상태)\s*(?:입니다|이에요|임(?!\w))(?!만|라|\s*\?)"
    r"|하게\s*되었습니다(?!만)|(?:되어|돼|하게\s*되어)\s*(?:안내|연락|알려)\s*드(?:립니다|려요|렸습니다|림))"
)
# 이미 잡힌 예약을 알리는 말. 예약을 받는 기간이나 "예약 완료 후 입금"처럼 앞으로 할 일은 아니다.
_BOOKED = re.compile(
    r"예약(?:(?:(?![.!?]\s).){0,30}?(?:확정|완료|접수|변경|등록))?\s*"
    r"(?:되었|됐|되셨|하였|했|하셨)(?:습니다|어요|음(?!에)|으니)(?!\s*\?)"
    r"|예약(?:(?![.!?]\s).){0,30}?(?:확정|완료)(?:입니다|(?=\s*(?:$|[^\w\s?]|\d|안내)))"
    r"|예약일(?=입니다|은|이|\s*[:(]|시)|예약(?:하신|된)"
)
# 옮겼다고 끝맺은 말. "연장은 앱에서"나 "연장되지 않습니다"처럼 옮기지 않은 글까지 보면, 이름이 같은 다른
# 일의 마감을 놓친다.
_AGAIN = r"(?:(?:다시|재|더|또|추가로?|자동(?:으로)?|일괄)\s*)*"
_CHANGE = r"(?:연장|연기|변경|조정)"
_DONE = r"[이을]?\s*(?:(?:처리|신청|접수)[가이]?\s*)?(?:완료\s*)?"
_MOVED = (
    rf"{_AGAIN}(?:{_CHANGE}{_DONE}(?:되었|됐|되셨|하였|했|하셨|(?:해|하여)\s*드렸)"
    r"|늘어났|늘렸|늦춰졌|늦췄|미뤄졌|미뤘|앞당겨졌|앞당겼|당겨졌|바뀌었|바꿨)"
    # "이미 연장하셨거나 반납하신 경우 무시하세요"처럼 이어지는 말은 옮겼다고 알리는 말이 아니다.
    r"(?!\s*(?:다면|다는|으면|는지|습니까|을|던|나요|지|거나|더라도|어도|는데|음에도))"
)
# "연장됩니다"나 "[기한 연장]"은 옮긴 글에도, "앱에서 신청하면 7일 연장됩니다"처럼 방법만 알리는 글에도 적힌다.
_MOVING = (
    rf"{_AGAIN}{_CHANGE}(?:{_DONE}(?:합니다|됩니다|(?:되어|돼)(?![야도]))"
    r"|(?=\s*(?:안내(?!문?[은는을를])|완료(?!\s*(?:시|후|하|되|까지))|[)\]]\s*\S)))"
)
# 그런 글에 적히는 조건과 방법.
_IF = (
    r"(?:하|되|시|으|르|리|이)면(?=[\s,])|려면|(?:[가-힣]\s|신청|요청)시(?=[\s,])|경우|회원(?!님)"
    # "예약자가 없는 도서는", "예약자가 없을 때"
    r"|[있없](?:는|을\s*때)"
)
_HOW = re.compile(
    rf"{_IF}|신청|요청|가능|자동|[가-힣]\s*수\s*[있없]|\d\s*회|버튼|누르|눌러|참[고조]"
    r"|(?:앱|홈페이지|누리집|창구|전화)(?:에서|[을를]|으?로)"
    r"|(?:연장|연기|변경|문의|확인|전화|연락|방문)\s*(?:[은을]|하|해|바랍|주)"
)
# "상담 날짜"나 "이벤트 기간"은 기한이 아니다.
_TASK = r"(?:신청|접수|제출|납부|반납|대출|대여|검진|등록|결제|입금|유효)\s*"
_DUE = (
    rf"(?:(?:{_TASK})?(?:기한|마감|만기|납기)|{_TASK}(?:기간|(?:예정)?일(?!정)|날짜))"
    r"(?:\s*(?:일(?!정)|날짜))?[이가은는을를]?\s*"
)
_LONGER = r"(?:(?:\d+|한|두)\s*(?:일|주일?|개월|달)\s*)?"
_DEADLINE_MOVED = re.compile(_DUE + _LONGER + _MOVED)
_DEADLINE_MOVING = re.compile(_DUE + _LONGER + _MOVING)
# 새 날짜와 함께 옮겼다는 말. 다른 말이 끼면 그 날짜로 옮긴 것이 아니다.
_DATE = (
    r"(?:[\d\s./:()~∼–-]|[년월화수목금토일시분주달말]|요일|오[전후]|자정|정오|까지|에서|부터|기존|당초|원래"
    r"|이번|이달|다음|연말|오늘|내일|모레)"
)
_MOVED_TO = re.compile(
    rf"(?:{_DUE}(?:시간[이은을]?\s*)?({_DATE}{{1,40}})로|({_DATE}{{1,40}})까지로?)"
    rf"\s*(?:{_MOVED}|({_MOVING}|{_CHANGE}\s*$))"
)
# 옛 때와 새 때를 함께 적는 말. "변경은 전날 18시까지"는 방법이고 "변경 후에는"은 조건이다.
_RESCHEDULED = re.compile(
    rf"{_MOVED}|[시분일반\d)]\s*으?로\s*{_CHANGE}|변경\s*후(?!에)"
    r"|(?:기존|변경).{0,40}?(?:→|->|⇒|➡)"
    rf"|기존\s*:?\s*{_DATE}{{2,40}}변경\s*:?\s*\d|옮(?:겼|겨졌|겨\s*드렸)(?:습니다|어요|음(?!에))"
)
# 예약이 아니라 기한이나 장소를 바꿨다는 앞말. "기한이 31일에서 12일로 (변경되었습니다)"
_NOT_A_VISIT = re.compile(
    r"(?:기한|마감|만기|납기|기간|장소|위치|담당[가-힣]*|(?:운영|영업|접수)\s*시간)일?[이가은는을를의]?\s*"
    rf"(?:{_DATE}{{1,40}}(?:으?로)?)?\s*$|까지로?\s*$"
)
# 끝맺지 않았어도 예약을 옮기거나 취소한다고 알리는 말. "취소 안내는 앱에서"는 아니다.
_ANNOUNCED = re.compile(
    r"(?:취소|변경|연기|조정)\s*(?:처리\s*)?"
    r"(?:합니다|됩니다|드립니다|되어(?![도야])|됨|완료(?!\s*(?:시|후|하|되|까지|버튼))"
    r"|(?:안내|알림|통보)(?:\s*드립니다|\s*[\])>.:]?\s*(?:$|\d{1,2}\s*[월/.])))"
    r"|옮(?:깁니다|겨집니다|겨\s*드립니다)"
)
# 그 말이 방법이나 조건만 알리는 앞말. "변경 및 취소 안내", "10분 뒤 자동 취소됩니다"
_RULE = re.compile(
    rf"{_IF}|(?:변경|취소|환불|문의)\s*(?:및|[/·,&]|이나|또는|하거나)\s*(?:예약\s*)?$|자동\s*$"
)
# 무엇의 예약인지 적은 말과, 어느 예약인지 밝히지 않은 말.
_BOOKING_OF = re.compile(r"([가-힣A-Za-z]*)\s*(?:예약|진료|방문)")
_ANY_BOOKING = re.compile(
    r"^[월시분]?$|(?:님|님의|귀하|귀하의|신|된|로|게|일|기존|이번|해당|오전|오후|병원|의원|센터|온라인|네이버|카카오)$"
)
# 잡아 둔 예약이 없어져 다시 잡으라는 말. "재예약은 앱에서"처럼 방법만 알리는 글은 아니다.
_REBOOK = re.compile(
    r"(?:다시|(?<![가-힣])재)\s*(?:예약|신청|접수)[을를이가]?\s*"
    r"(?:하세요|하십시오|하시기|하셔야|해야|해\s*주|부탁|바랍니다|바라며|필요)"
    r"|(?:날짜|일정|예약)[를을]?\s*다시\s*(?:잡아\s*주|잡으|정해\s*주)"
    r"|다시\s*(?:날짜|일정|예약)[를을]?\s*(?:잡아\s*주|잡으|정해\s*주)"
)
LABELS = re.compile(r"\[(?:주소|번호|금액|이름)\]")


def says_cancelled(text: str) -> bool:
    """무언가 취소됐다고 말하는가. 새 시각도 함께 알리는 글일 수 있어, 이것만으로 버리지는 않는다."""
    return bool(_CANCELLED.search(unicodedata.normalize("NFKC", text)))


def says_booked(text: str) -> bool:
    """이미 잡힌 예약을 알리는 글인가. 그러면 함께 적힌 기한까지 하라고 재촉할 일이 아니다."""
    return bool(_BOOKED.search(text)) and not asks_rebooking(text)


def asks_rebooking(text: str) -> bool:
    """잡아 둔 예약이 없어졌다는 글인가. 그러면 일정에 남아 있는 방문을 갈 날로 믿을 수 없다."""
    if _clean(text, _SENDS_CODE) is None:
        return False  # 광고이거나 인증 값을 보내는 글이다.
    return says_cancelled(text) or bool(_REBOOK.search(unicodedata.normalize("NFKC", text)))


def says_moved(text: str) -> bool:
    """예약이나 기한을 옮겼다는 글인가. 그러면 적힌 때 가운데 하나는 옛것일 수 있다."""
    return bool(_RESCHEDULED.search(" ".join(unicodedata.normalize("NFKC", text).split())))


def moves_booking(text: str) -> bool:
    """예약을 옮겼다는 글인가. 기한이나 장소만 바꿨다는 글은 아니다."""
    return any(True for _ in _said_of_a_visit(_RESCHEDULED, text))


def may_drop_booking(text: str) -> bool:
    """예약을 옮기거나 취소한다는 글일 수 있는가. 방법이나 조건만 알리는 글은 아니다.

    예약이 그대로인데 잘못 보면 한 번 더 알릴 뿐이지만 놓치면 진짜 마감을 잃는다. 그래서 says_cancelled보다
    넓게 본다.
    """
    announced = _said_of_a_visit(_ANNOUNCED, text)
    return moves_booking(text) or any(not _RULE.search(lead) for lead in announced)


def _said_of_a_visit(pattern: re.Pattern[str], text: str) -> Iterator[str]:
    """바꿨다고 알리는 말마다 같은 문장에서 그 앞에 적힌 말. 기한이나 장소를 바꿨다는 말은 뺀다."""
    if _clean(text, _SENDS_CODE) is None:
        return  # 광고이거나 인증 값을 보내는 글이다.
    text = " ".join(unicodedata.normalize("NFKC", text).split())
    for found in pattern.finditer(text):
        lead = re.split(r"[.!?]\s", text[: found.start()])[-1]
        # 연장하는 것은 예약이 아니라 기한이다.
        if not re.search("연장|늘", found[0]) and not _NOT_A_VISIT.search(lead):
            yield lead


def may_book(subject: str, text: str) -> bool:
    """글에 적힌 예약이 이 일(subject)의 예약일 수 있는가.

    "고객님의 예약"은 무엇인지 적지 않았고, "검진 예약"은 건강검진을 줄인 말이다. "커트 예약"은 다른 일이다.
    """
    text = unicodedata.normalize("NFKC", text)
    subject = "".join(subject.split()).removesuffix("예약")
    names = _BOOKING_OF.findall(text)
    return subject in "".join(text.split()) or any(
        name in subject or _ANY_BOOKING.search(name) for name in names
    )


def moves_deadline(text: str, deadline: datetime, received: datetime) -> bool:
    """기한을 deadline으로 바꿨다고 알리는 글인가. 그러면 앞서 읽은 마감은 이제 틀린 말이다."""
    text = " ".join(unicodedata.normalize("NFKC", text).split())
    if _DEADLINE_MOVED.search(text):
        return True
    # 끝맺지 않은 말이면 뒤에 새 마감이 적혀 있어야 옮긴 글이다. "8일까지입니다. 다자녀 가정은 대출 기간이
    # 7일 연장됩니다"는 대상만 알린다. "신청 기간"의 '신청'은 방법이 아니다.
    moving = _DEADLINE_MOVING.search(text)
    if moving and not _HOW.search(re.sub(_DUE, " ", text)):
        if states_day(deadline, text[moving.end() :], received):
            return True
    for found in _MOVED_TO.finditer(text):
        # "신청하면 31일까지 연장됩니다"는 아직 옮기지 않은 글이다. 앞의 문장에 적힌 조건은 보지 않는다.
        lead = re.split(r"[.!?]\s", text[: found.start()])[-1]
        if found[3] and re.search(_IF, lead + found[0]):
            continue
        # "운영시간이 18시로 변경"이나 "휴관이 31일까지 연장"처럼, 기한이 아닌 것을 옮긴 말이 함께 적힐 수 있다.
        day = found[1] or found[2]
        if confirm(deadline, [day], day, received, deadline=True):
            return True
    return False


def names_a_plan(text: str) -> bool:
    """적힌 이름만 보고 본인 일정의 소식으로 여겨도 되는 글인가.

    광고, 인증 값을 보내는 글, 취소를 알리는 글은 이름이 같아도 그 일정을 지키라는 소식이 아니다. 모델에
    보내지 않을 글보다 좁게 본다. 여기서는 글을 밖으로 보내지 않고, 잘못 빼면 겹친 일정을 놓친다.
    """
    return _clean(text, _SENDS_CODE) is not None and not says_cancelled(text)


def prepare(text: str) -> str | None:
    """모델에 보낼 글을 돌려준다. 보낼 필요가 없으면 None이다.

    인증 값이 든 글, 광고라고 밝힌 글, 때를 말하지 않는 글은 보내지 않는다. 나머지에서도 업무명과 시각을
    읽는 데 필요 없는 것을 지운다. 형식이 정해진 것만 지울 수 있어, 글로 풀어 쓴 개인정보는 남는다.
    """
    cleaned = _clean(text, _AUTH)
    return cleaned if cleaned and _WHEN.search(cleaned) else None


def _clean(text: str, auth: re.Pattern[str]) -> str | None:
    """필요 없는 것을 지운 글. 광고이거나 auth에 맞는 말과 인증 값이 함께 있으면 None이다."""
    # 전각으로 적은 수와 기호도 같은 규칙으로 읽는다. "①2시"의 ①은 그러다 옆의 수에 붙으므로 먼저 지운다.
    plain = unicodedata.normalize("NFKC", _BULLET.sub(" ", text))
    if len(plain) > MAX_PLAIN:
        # "1월 15일"이 "1월 1"로 잘리지 않게, 잘린 자리에 걸친 말은 통째로 버린다.
        plain = plain[:MAX_PLAIN].rsplit(maxsplit=1)[0]
    text = " ".join(_RELAYED.sub("", plain).split())
    if _AD.match(text):
        return None
    for pattern, label in (
        (_MAIL, "[주소]"),
        (_LINK, "[주소]"),
        (_PASSWORD, r"\1[번호]"),
        (_PHONE, "[번호]"),
        (_DIGITS, "[번호]"),
        (_MONEY, "[금액]"),
        (_NAME, "[이름] "),
    ):
        text = pattern.sub(label, text)
    text = " ".join(text.split())
    if auth.search(text) and (_CODE.search(text) or _SPELLED_CODE.search(text)):
        return None
    return text
