"""기기가 허용한 장바구니 수량과 화면의 상태를 모델 판단과 별도로 확인한다."""

import re

from app.contracts.mobile_use import Element, Screen

_ADD = re.compile(
    r"(?:\d+개)?(?:[\d,]+원)?(?:(?:장바구니(?:에)?)?담기|장바구니(?:에)?(?:넣기|추가하기))|"
    r"장바구니(?:에)?추가|addto(?:cart|basket)",
    re.I,
)
_VIEW = re.compile(r"장바구니(?:보기|확인|가기)?|(?:view)?cart", re.I)
_UP = re.compile(r"[+＋]|(?:수량)?(?:증가|늘리기|더하기|플러스)|수량추가|increasequantity", re.I)
_DOWN = re.compile(r"[-−－]|(?:수량)?(?:감소|줄이기|빼기|마이너스)|decreasequantity", re.I)
_ADDED = re.compile(
    r"담았|담겼|담기완료|장바구니.*(?:추가되었|추가됐|넣었)|addedto(?:cart|basket)", re.I
)


def control(label: str) -> str | None:
    compact = re.sub(r"\s+", "", label)
    for pattern, kind in ((_ADD, "add"), (_VIEW, "view"), (_UP, "up"), (_DOWN, "down")):
        if pattern.fullmatch(compact):
            return kind
    return None


def visible_count(screen: Screen) -> int | None:
    counts = set()
    for element in screen.elements:
        label = re.sub(r"\s+", "", element.label)
        if match := re.fullmatch(r"(?:수량[:：]?)?([0-9]{1,3})개?", label):
            counts.add(int(match[1]))
        elif control(label) == "add" and (match := re.match(r"(\d+)개", label)):
            counts.add(int(match[1]))
    return counts.pop() if len(counts) == 1 else None


def check_tap(kind: str, quantity: int, screen: Screen, *, sent: bool) -> None:
    if kind == "view":
        return
    if sent:
        raise ValueError("이미 담기를 요청했습니다.")
    count = visible_count(screen)
    if kind == "add" and count == quantity:
        return
    if count is not None and (
        kind == "up" and count < quantity or kind == "down" and count > quantity
    ):
        return
    raise ValueError("현재 수량과 요청을 확인해 주세요.")


def confirmed(target: Element, screen: Screen, quantity: int) -> bool:
    label = re.sub(r"\s+", "", target.label)
    if re.search(r"실패|못했|없어|없습|않|취소|오류|했나요|[?？]", label):
        return False
    counts = re.findall(r"(\d+)개", label)
    if counts and counts != [str(quantity)]:
        return False
    if _ADDED.search(label):
        return True
    # 장바구니의 상품 행으로 확인할 때는 배지나 위쪽 전체 개수를 근거로 쓰지 않는다.
    return (
        any(e.role == "heading" and e.label.strip() == "장바구니" for e in screen.elements)
        and target.role == "text"
        and bool(counts)
        and not re.fullmatch(r"(?:총|수량)?\d+개", label)
        and "장바구니" not in label
    )
