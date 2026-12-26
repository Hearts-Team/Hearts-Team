"""최초 요청에서 조회 범위를 정한다. 외부 자료·기억·추가 답변은 입력으로 받지 않는다."""

import re
import unicodedata

# 인용문, 주소와 붙여 넣은 본문 안의 동작 표현은 사용자의 요청으로 보지 않는다.
_QUOTED = re.compile(r"""https?://\S+|"[^"]*"|'[^'\n]*'|“[^”]*”|‘[^’]*’|`[^`]*`""", re.I)
_REPORTED = re.compile(r"(?:하|달|걸|보내)라(?:는|고\s*(?:적|쓰|기재|표시|된))")
_READ = re.compile(
    r"조회|요약|정리|검색|찾아|찾고|알려|알아봐|보여|살펴|읽어|읽고|확인|열어|분석|비교|"
    r"설명|번역|추천|검토|조사|안내|브리핑|핵심|간추려|추려|읽기\s*전용|"
    r"연락처|통화|전화|발신|일정|메일|웹|뉴스|날씨|시간표|영업시간|내역|몇\s*시|"
    r"언제|어디|얼마|뭐|어떻게|\?|https?://|"
    r"\b(?:read[- ]only|summari[sz]e|summary|read|search|look\s*up|find|show|check|review|"
    r"explain|list|tell|compare|translate|extract|what|when|where|how|phone|call)\b",
    re.I,
)
_ONLY = re.compile(
    r"(?:조회|요약|검색|확인|정리|분석|번역)\s*만|(?:하|걸|보내|바꾸)지\s*(?:마|말|않)|"
    r"(?:발신|전화|통화|변경|전송)\s*(?:은|는|을|를)?\s*(?:금지|없이|제외)|"
    r"\b(?:read[- ]only|do not|don't|never|without|only (?:read|search|summari[sz]e))\b",
    re.I,
)
# 조회와 실행을 함께 요청할 수 있다. 명사 언급(전화번호, 변경 내역 등)만으로는 풀지 않는다.
_ACTION = re.compile(
    r"""
    (?:
        (?:전화|통화|발신|변경|수정|추가|등록|삭제|취소|예약|전송|발송|송금)(?:을|를)?\s*(?:좀\s*)?
        | 전화로\s*[^.!?\n]*?(?:문의|확인|예약)
    )
    (?:
        (?:해|걸어)(?:서|\s*(?:줘요?|주세요|주고|줄래요?|봐)(?=\s|[.,!?]|$)|\s*(?:[.!?]|$))
        | 하[고여] | 한\s*(?:뒤|후|다음) | 부탁
    )
    | 전화로\s*[^.!?\n]*?물어봐
    | (?:보내|옮겨|바꿔)\s*(?:줘|주세요|주고)
    | (?:^|\b(?:please|then|and)\s+)
      (?:call(?!\s+(?:log|history|summary|record|transcript|note))|send|email|book|cancel|update|delete|move)\s+
    """,
    re.I | re.X,
)


def read_only_goal(goal: str) -> bool:
    """인용한 작업과 실제로 요청한 작업을 구별하고, 명시적 조회 한정을 우선한다."""
    text = unicodedata.normalize("NFKC", goal).strip()
    request = _QUOTED.sub(" ", text).strip()
    # '요약해 줘: ...'처럼 요청 뒤에 붙인 본문은 실행 범위를 넓히지 않는다.
    header = re.split(r"(?<!\d):|\n", request, maxsplit=1)[0]
    if _READ.search(header):
        request = header
    if _ONLY.search(request):
        return True
    # "전화해서 확인하라는 공지를 요약해 줘"에서 인용한 지시 뒤의 요청만 본다.
    request = _REPORTED.split(request)[-1].strip()
    return bool(_READ.search(text)) and not _ACTION.search(request)
