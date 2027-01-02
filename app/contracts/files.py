"""채팅에 첨부하는 사진과 파일의 공통 규격.

원본은 비공개 저장소(S3 또는 로컬 폴더)에, 찾는 데 필요한 정보는 Runtime 저장소에 둔다. 둘 다 같은
기한에 지운다. 실행 기록과 체크포인트에는 원본이나 추출한 글을 넣지 않고 file_id만 남긴다.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from hashlib import sha256
from typing import Protocol
from uuid import UUID

from pydantic import AwareDatetime, Field

from ._base import Contract

MAX_FILES = 5
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 50
# 문서에서 뽑은 글을 모델에 보내는 한도. 넘으면 앞부분만 보내고 잘렸다고 알린다.
MAX_TEXT_CHARS = 60_000
RETENTION_DAYS = 30
# 올렸지만 메시지로 보내지 않은 파일을 지우는 시간.
UNSENT_MINUTES = 60
# 한 사람이 보관할 수 있는 개수와 용량.
MAX_STORED_FILES = 200
MAX_STORED_BYTES = 500 * 1024 * 1024

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class FileKind(StrEnum):
    IMAGE = "image"
    PDF = "pdf"
    DOCUMENT = "document"


# HEIC 등 다른 사진 형식은 앱이 JPEG로 바꿔 보낸다.
FILE_TYPES: dict[str, FileKind] = {
    "image/jpeg": FileKind.IMAGE,
    "image/png": FileKind.IMAGE,
    "image/webp": FileKind.IMAGE,
    "application/pdf": FileKind.PDF,
    DOCX: FileKind.DOCUMENT,
    XLSX: FileKind.DOCUMENT,
    "text/plain": FileKind.DOCUMENT,
    "text/markdown": FileKind.DOCUMENT,
    "text/csv": FileKind.DOCUMENT,
}


class FileSupport(Contract):
    """GET /config의 attachments. 저장소가 없거나 모델이 사진을 읽지 못하면 필드 값이 null이다."""

    version: int = 1
    max_files: int = MAX_FILES
    max_bytes: int = MAX_FILE_BYTES
    types: tuple[str, ...] = tuple(FILE_TYPES)
    retention_days: int = RETENTION_DAYS


class FileView(Contract):
    """업로드 응답. 저장 위치와 다른 사람의 정보는 넣지 않는다."""

    file_id: UUID
    name: str
    media_type: str
    size: int
    expires_at: AwareDatetime


class StoredFile(Contract):
    """원본을 찾는 데 필요한 정보. 사용자에 대한 기억이 아니며 원본과 함께 지운다."""

    file_id: UUID
    name: str = Field(min_length=1, max_length=120)
    media_type: str
    kind: FileKind
    size: int = Field(gt=0)
    # 원본의 SHA-256. 같은 file_id로 다른 내용을 다시 올리는 요청을 거절한다.
    digest: str = Field(repr=False)
    # 저장소 안의 이름. 무작위 값이며 사용자, 파일 이름, 날짜를 담지 않는다.
    blob: str = Field(repr=False)
    uploaded_at: AwareDatetime
    expires_at: AwareDatetime
    # 메시지로 보낸 뒤 참이 된다. 그 전에는 UNSENT_MINUTES 뒤에 지운다.
    sent: bool = False
    pages: int | None = None
    # 함께 쓴 글의 앞부분과 나중에 찾기 위한 짧은 설명.
    said: str = Field(default="", max_length=500, repr=False)
    summary: str = Field(default="", max_length=200, repr=False)

    @property
    def revision(self) -> str:
        """재업로드를 구분한다. 실행 기록에는 원본 위치나 내용의 해시를 넣지 않는다."""
        return sha256(f"{self.file_id}:{self.blob}".encode()).hexdigest()

    def view(self) -> FileView:
        return FileView(
            file_id=self.file_id,
            name=self.name,
            media_type=self.media_type,
            size=self.size,
            expires_at=self.expires_at,
        )


@dataclass(frozen=True)
class FileContent:
    """모델에 보낼 내용. 사진과 PDF는 data, 문서는 text만 채운다."""

    file: StoredFile
    data: bytes | None = field(default=None, repr=False)
    text: str | None = field(default=None, repr=False)
    truncated: bool = False


class FileProblem(Exception):
    """code만 밖으로 보낸다. 파일 이름과 내용을 오류나 로그에 넣지 않는다."""

    CODES = {
        "unsupported": (
            415,
            "지원하지 않는 파일이에요. 사진, PDF, Word, Excel, 텍스트만 보낼 수 있어요.",
        ),
        "too_large": (413, "파일이 너무 커요. 10MB 이하만 보낼 수 있어요."),
        "too_long": (422, "PDF는 50쪽까지 보낼 수 있어요."),
        "locked": (422, "암호가 걸린 파일은 읽을 수 없어요. 암호를 풀고 다시 보내 주세요."),
        "unreadable": (422, "파일을 읽을 수 없어요. 손상되지 않았는지 확인해 주세요."),
        "conflict": (409, "같은 번호로 다른 파일을 올렸어요. 다시 선택해 주세요."),
        "full": (429, "보관할 수 있는 파일이 가득 찼어요. 채팅에서 필요 없는 파일을 지워 주세요."),
        "missing": (404, "파일이 없거나 보관 기간이 지났어요. 다시 올려 주세요."),
        "unavailable": (503, "파일 저장소를 확인하지 못했어요. 잠시 후 다시 시도해 주세요."),
    }

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code
        self.status, self.detail = self.CODES[code]


class Files(Protocol):
    """한 소유자(Scope)의 파일. 다른 소유자의 file_id는 없는 파일과 똑같이 missing이다."""

    async def add(self, file_id: UUID, name: str, media_type: str, data: bytes) -> StoredFile:
        """검사하고 저장한다. 같은 file_id와 같은 내용을 다시 올리면 기존 기록을 돌려준다."""
        ...

    async def send(self, file_ids: Sequence[UUID], said: str) -> list[StoredFile]:
        """메시지로 보낸 파일로 바꾸고 기한을 RETENTION_DAYS로 늘린다.

        하나라도 없으면 아무것도 바꾸지 않고 missing을 낸다. 이미 보낸 파일은 기한과 said를 바꾸지 않는다.
        """
        ...

    async def get(self, file_id: UUID) -> StoredFile: ...

    async def recent(self) -> list[StoredFile]:
        """메시지로 보냈고 기한이 남은 파일을 최근 순서로 모두 돌려준다."""
        ...

    async def open(self, file_id: UUID) -> FileContent: ...

    async def describe(self, file_id: UUID, summary: str, *, revision: str | None = None) -> None:
        """그 사이 지워졌거나 다른 버전으로 바뀐 파일에 옛 설명을 붙이지 않는다."""
        ...

    async def delete(self, file_id: UUID) -> bool:
        """원본을 먼저 지우고 기록을 지운다. 이미 없으면 False다."""
        ...
