"""휴대폰 시험에서만 쓰는 예약처. 예약 기록을 Hearts와 따로 보관하고 2시간 뒤 지운다."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from app.contracts import Scope
from app.contracts.interfaces import ActionConflict
from app.interaction.clinic import ClinicReceipt, Reservation
from app.runtime.checks import overlaps

KEEP = timedelta(hours=2)


class Clinic:
    def __init__(self, now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.now = now
        self._receipts: dict[UUID, ClinicReceipt] = {}

    def _expire(self) -> datetime:
        at = self.now()
        self._receipts = {k: r for k, r in self._receipts.items() if at < r.recorded_at + KEEP}
        return at

    def _taken(self, booking: Reservation) -> bool:
        """한 예약은 같은 일정 버전에서 한 번만 옮긴다. 같은 예약처의 겹친 시간도 받지 않는다."""
        return any(
            r.status == "confirmed"
            and r.booking.clinic_ref == booking.clinic_ref
            and (
                r.booking.source_revision == booking.source_revision
                or overlaps(r.booking.window, booking.window)
            )
            for r in self._receipts.values()
        )

    async def book(self, operation_id: UUID, booking: Reservation) -> ClinicReceipt:
        at = self._expire()
        if saved := self._receipts.get(operation_id):
            if saved.booking != booking:
                raise ActionConflict("이미 다른 내용으로 등록된 예약입니다.")
            return saved
        refused = booking.window.start <= at or self._taken(booking)
        receipt = ClinicReceipt(
            receipt_id=uuid4(),
            operation_id=operation_id,
            booking=booking,
            status="declined" if refused else "confirmed",
            version=1,
            recorded_at=at,
        )
        self._receipts[operation_id] = receipt
        return receipt

    async def receipt(self, owner: Scope, operation_id: UUID) -> ClinicReceipt | None:
        self._expire()
        saved = self._receipts.get(operation_id)
        return saved if saved and saved.booking.owner == owner else None

    def discard(self, owner: Scope) -> None:
        """시험을 초기화할 때 이 소유자의 기록만 지운다."""
        self._receipts = {k: r for k, r in self._receipts.items() if r.booking.owner != owner}
