"""첨부 파일의 내용 검사와 글 추출. 형식은 앱이 알린 값이 아니라 내용으로 확인한다.

LangGraph와 DB 드라이버를 불러오지 않는다. 오래 걸리므로 모두 작업 스레드에서 부른다.
"""

import logging
import re
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from io import BytesIO
from typing import IO
from xml.parsers import expat
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from app.contracts.files import (
    DOCX,
    FILE_TYPES,
    MAX_FILE_BYTES,
    MAX_PDF_PAGES,
    MAX_TEXT_CHARS,
    XLSX,
    FileKind,
    FileProblem,
)

# 해석기의 경고에는 셀 값처럼 파일 내용이 들어갈 수 있어 서버 로그에 남기지 않는다.
logging.getLogger("pypdf").setLevel(logging.CRITICAL)
warnings.filterwarnings("ignore", module="openpyxl")

MAX_SIDE = 2048
# 50MP 휴대폰 사진까지 받는다. JPEG는 줄여서 펼치지만 PNG와 WebP는 전체를 메모리에 펼친다.
MAX_JPEG_PIXELS = 8192 * 6144
MAX_PIXELS = MAX_JPEG_PIXELS // 2
# 화면 캡처의 작은 글자는 PNG로 남기고, 이보다 큰 사진은 JPEG로 바꾼다.
MAX_PNG_BYTES = 3 * 1024 * 1024
# 작은 ZIP이 서버 메모리를 채우지 못하게 압축을 푼 크기와 개수를 먼저 본다.
MAX_UNZIPPED = 50 * 1024 * 1024
MAX_ENTRIES = 5_000
MAX_SHEET_ELEMENTS = 4_000_000
MAX_TREE_ELEMENTS = 300_000
MAX_SHEET_ROWS = 200_000

_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1a\x1c-\x1f]")
_MAIN_PARTS = {
    DOCX: (DOCX + ".main+xml", "word/document.xml"),
    XLSX: (XLSX + ".main+xml", "xl/workbook.xml"),
}
_WORD = {
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://purl.oclc.org/ooxml/wordprocessingml/main",
}
_COMPATIBILITY = "http://schemas.openxmlformats.org/markup-compatibility/2006"


@dataclass(frozen=True)
class Prepared:
    """검사를 마치고 저장할 사본. 사진은 위치 등 부가 정보를 뺀 새 파일이다."""

    kind: FileKind
    media_type: str
    data: bytes = field(repr=False)
    pages: int | None = None


@contextmanager
def _private_errors() -> Iterator[None]:
    """해석기의 오류 문구에도 파일 내용이 들어갈 수 있어 분류만 밖으로 보낸다."""
    try:
        yield
    except FileProblem:
        raise
    except Exception:
        raise FileProblem("unreadable") from None


def prepare(media_type: str, data: bytes) -> Prepared:
    kind = FILE_TYPES.get(media_type)
    if kind is None:
        raise FileProblem("unsupported")
    if not data:
        raise FileProblem("unreadable")
    if len(data) > MAX_FILE_BYTES:
        raise FileProblem("too_large")
    if kind is FileKind.DOCUMENT:
        read_text(media_type, data)
        return Prepared(kind, media_type, data)
    with _private_errors():
        if kind is FileKind.PDF:
            return Prepared(kind, media_type, data, _pdf_pages(data))
        return _image(data)


def read_text(media_type: str, data: bytes) -> tuple[str, bool]:
    """문서의 글과, 한도를 넘어 뒤를 잘랐는지를 돌려준다. 글이 없는 문서는 빈 문자열이다."""
    text = _Text()
    with _private_errors():
        try:
            if media_type == DOCX:
                _docx(data, text)
            elif media_type == XLSX:
                _xlsx(data, text)
            else:
                text.add(_plain(data))
        except _Full:
            pass
    return "".join(text.parts), text.truncated


class _Full(Exception):
    """한도까지 모았으니 나머지는 읽지 않는다."""


class _Text:
    def __init__(self):
        self.parts: list[str] = []
        self.left = MAX_TEXT_CHARS
        self.truncated = False

    def add(self, piece: str) -> None:
        self.parts.append(piece[: self.left])
        if len(piece) > self.left:
            self.truncated = True
            raise _Full
        self.left -= len(piece)


def _image(data: bytes) -> Prepared:
    # 해석기는 처음 쓸 때 불러온다. 첨부를 끈 서버의 시작 시간과 메모리를 늘리지 않는다.
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        image = Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP"))
    except UnidentifiedImageError:
        raise FileProblem("unsupported") from None
    except Image.DecompressionBombError:
        raise FileProblem("too_large") from None
    # 여러 장을 담은 휴대폰 JPEG는 MPO로 열린다. 첫 장만 쓴다.
    jpeg = image.format in ("JPEG", "MPO")
    png = image.format == "PNG"
    if image.width * image.height > (MAX_JPEG_PIXELS if jpeg else MAX_PIXELS):
        raise FileProblem("too_large")
    if not jpeg:
        if image.has_transparency_data:
            image = image.convert("RGBA")
        elif image.mode.startswith("I"):
            # 16비트 흑백은 그대로 바꾸면 밝은 곳이 모두 흰색이 된다.
            image = image.convert("I").point(lambda value: value * (1 / 256)).convert("L")
        elif image.mode not in ("L", "RGB"):
            image = image.convert("RGB")
    image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
    image.load()
    try:
        image = ImageOps.exif_transpose(image)
    except Exception:
        pass  # 손상된 EXIF는 회전 정보가 없는 것으로 본다.
    if image.mode == "RGBA" and image.getchannel("A").getextrema()[0] == 255:
        image = image.convert("RGB")
    # Pillow는 저장할 때 색 프로필과 설명을 info에서 다시 가져온다.
    image.info.clear()

    if png or image.mode == "RGBA":
        encoded = _encode(image, "PNG")
        if len(encoded) <= MAX_PNG_BYTES:
            return Prepared(FileKind.IMAGE, "image/png", encoded)
    if image.mode == "RGBA":
        page = Image.new("RGB", image.size, "white")
        page.paste(image, mask=image.getchannel("A"))
        image = page
    elif image.mode not in ("L", "RGB"):
        image = image.convert("RGB")
    encoded = _encode(image, "JPEG", quality=88, optimize=True)
    return Prepared(FileKind.IMAGE, "image/jpeg", encoded)


def _encode(image, name: str, **options) -> bytes:
    output = BytesIO()
    image.save(output, name, **options)
    return output.getvalue()


def _pdf_pages(data: bytes) -> int:
    from pypdf import PdfReader

    if b"%PDF-" not in data[:1024]:
        raise FileProblem("unsupported")
    reader = PdfReader(BytesIO(data))
    if reader.is_encrypted:
        raise FileProblem("locked")
    pages = len(reader.pages)
    if pages > MAX_PDF_PAGES:
        raise FileProblem("too_long")
    if not pages:
        raise FileProblem("unreadable")
    return pages


def _plain(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp949"):
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if _CONTROL.search(text):
            break
        return text.replace("\r\n", "\n")
    raise FileProblem("unsupported")


@contextmanager
def _package(media_type: str, data: bytes) -> Iterator[tuple[ZipFile, str]]:
    """Office 문서의 ZIP과 본문 위치. 압축을 풀기 전에 크기와 형식을 확인한다."""
    if data.startswith(_OLE):
        # 암호를 건 문서는 ZIP이 아니라 이 형식 안에 들어 있다. 나머지는 예전 doc와 xls다.
        encrypted = "EncryptedPackage".encode("utf-16-le") in data
        raise FileProblem("locked" if encrypted else "unsupported")
    if not data.startswith(b"PK"):
        raise FileProblem("unsupported")
    with ZipFile(BytesIO(data)) as package:
        entries = package.infolist()
        if any(entry.flag_bits & 1 for entry in entries):
            raise FileProblem("locked")
        # 다른 압축 방식은 한 번에 푸는 크기를 제한할 수 없고 Office도 쓰지 않는다.
        if any(entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED) for entry in entries):
            raise FileProblem("unreadable")
        # zipfile은 여기에 적힌 크기까지만 푼다. 작게 속이면 검사값이 맞지 않아 실패한다.
        if len(entries) > MAX_ENTRIES or sum(entry.file_size for entry in entries) > MAX_UNZIPPED:
            raise FileProblem("too_large")
        yield package, _main_part(package, *_MAIN_PARTS[media_type])


def _main_part(package: ZipFile, content_type: str, usual: str) -> str:
    found = []

    def start(name: str, attributes: dict[str, str]) -> None:
        if attributes.get("ContentType") == content_type:
            # 확장자 전체에 본문 형식을 지정한 파일에는 위치가 없다.
            found.append(attributes.get("PartName", usual).lstrip("/"))

    try:
        stream = package.open("[Content_Types].xml")
    except KeyError:
        raise FileProblem("unsupported") from None
    with stream:
        _parse(stream, start=start)
    if not found:
        raise FileProblem("unsupported")
    return found[0]


def _parse(
    stream: IO[bytes],
    *,
    start: Callable[[str, dict[str, str]], None] | None = None,
    end: Callable[[str], None] | None = None,
    text: Callable[[str], None] | None = None,
) -> None:
    """XML을 트리로 펼치지 않고 읽는다. Office 문서에 없는 DTD와 엔티티 정의는 거절한다."""

    def refuse(*_) -> None:
        raise FileProblem("unreadable")

    parser = expat.ParserCreate(namespace_separator=" ")
    parser.buffer_text = True
    parser.StartDoctypeDeclHandler = refuse
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = text
    while chunk := stream.read(65536):
        parser.Parse(chunk)
    parser.Parse(b"", True)


def _docx(data: bytes, text: _Text) -> None:
    with _package(DOCX, data) as (package, main):
        folder = main.rpartition("/")[0]
        notes = [f"{folder}/{name}.xml" for name in ("footnotes", "endnotes")]
        names = set(package.namelist())
        for part in (main, *(name for name in notes if name in names)):
            word = _Word(text)
            with package.open(part) as stream:
                _parse(stream, start=word.start, end=word.end, text=word.text)


class _Word:
    """문서에 보이는 순서대로 읽는다. 표는 한 행을 한 줄로 쓰고 칸을 |로 나눈다."""

    def __init__(self, out: _Text):
        self.out = out
        self.reading = False
        self.hidden = 0
        # 열린 행마다 지금까지 나온 칸의 수. 표 안의 표도 있다.
        self.cells: list[int] = []

    def _tag(self, name: str) -> tuple[str, bool]:
        space, _, tag = name.rpartition(" ")
        # 글상자는 옛 형식의 사본을, 옮긴 글은 원래 자리의 글을 함께 담고 있다.
        hides = (space == _COMPATIBILITY and tag == "Fallback") or (
            space in _WORD and tag == "moveFrom"
        )
        return tag if space in _WORD else "", hides

    def start(self, name: str, attributes: dict[str, str]) -> None:
        tag, hides = self._tag(name)
        self.hidden += hides
        if self.hidden:
            return
        if tag == "t":
            self.reading = True
        elif tag == "tab" and not attributes:
            # 속성이 있는 tab은 글자가 아니라 문단의 탭 위치 설정이다.
            self.out.add("\t")
        elif tag in ("br", "cr"):
            self.out.add("\n")
        elif tag == "tr":
            self.cells.append(0)
        elif tag == "tc" and self.cells:
            if self.cells[-1]:
                self.out.add(" | ")
            self.cells[-1] += 1

    def end(self, name: str) -> None:
        tag, hides = self._tag(name)
        if not self.hidden:
            if tag == "t":
                self.reading = False
            elif tag == "p":
                self.out.add(" " if self.cells else "\n")
            elif tag == "tr" and self.cells:
                self.cells.pop()
                self.out.add("\n")
        self.hidden -= hides

    def text(self, data: str) -> None:
        if self.reading and not self.hidden:
            self.out.add(data)


def _xlsx(data: bytes, text: _Text) -> None:
    with _package(XLSX, data) as (package, main):
        _check_workbook(package, main)

    from openpyxl import load_workbook

    book = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
    try:
        rows = MAX_SHEET_ROWS
        for sheet in book.worksheets:
            text.add(f"[시트: {sheet.title}]\n")
            # 파일에 적힌 표 크기가 틀리면 그 밖의 셀을 읽지 못한다.
            sheet.reset_dimensions()
            for row in sheet.iter_rows(max_row=1_048_576, values_only=True):
                rows -= 1
                if rows < 0:
                    # 빈 행만 수백만 줄인 파일도 있다. 여기까지 읽고 잘랐다고 알린다.
                    text.truncated = True
                    return
                _row(row, text)
    finally:
        book.close()


def _check_workbook(package: ZipFile, main: str) -> None:
    """openpyxl은 XML을 객체로 펼치므로 그 전에 DTD와 요소 수를 확인한다."""
    # 시트는 행마다 비우며 읽고, 서식과 연결 정보는 전체를 한 번에 펼친다.
    left = {"sheet": MAX_SHEET_ELEMENTS, "tree": MAX_TREE_ELEMENTS}
    for entry in package.infolist():
        name = entry.filename
        whole = name in (main, "xl/styles.xml") or name.startswith(("[", "docProps/"))
        budget = "tree" if whole or name.endswith(".rels") else "sheet"

        def start(*_, budget=budget) -> None:
            left[budget] -= 1
            if left[budget] < 0:
                raise FileProblem("too_large")

        with package.open(entry) as stream:
            try:
                _parse(stream, start=start)
            except expat.ExpatError:
                continue  # 표에 넣은 사진처럼 XML이 아닌 항목이다.


def _row(row: tuple, text: _Text) -> None:
    gap = ""
    written = False
    for value in row:
        if value is not None:
            text.add(gap + _cell(value))
            gap, written = "", True
        gap += "\t"
    if written:
        text.add("\n")


def _cell(value: object) -> str:
    if isinstance(value, bool):
        return str(value).upper()
    if isinstance(value, datetime):
        return value.isoformat(sep=" ").removesuffix(" 00:00:00")
    # 한 셀에 긴 글을 넣고 여러 번 참조해도 한도보다 크게 복사하지 않는다.
    return re.sub(r"[\t\r\n]+", " ", str(value)[: MAX_TEXT_CHARS + 1])
