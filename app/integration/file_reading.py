"""첨부 파일의 내용 검사와 글 추출. 형식은 앱이 알린 값이 아니라 내용으로 확인한다.

LangGraph와 DB 드라이버를 불러오지 않는다. 오래 걸리므로 모두 작업 스레드에서 부른다.
"""

import logging
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from io import BytesIO
from posixpath import join, normpath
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

# 해석기의 경고에는 파일 내용이 들어갈 수 있어 서버 로그에 남기지 않는다.
logging.getLogger("pypdf").setLevel(logging.CRITICAL)

MAX_SIDE = 2048
# 50MP 휴대폰 사진까지 받는다. JPEG는 줄여서 펼치지만 PNG와 WebP는 전체를 메모리에 펼친다.
MAX_JPEG_PIXELS = 8192 * 6144
MAX_PIXELS = MAX_JPEG_PIXELS // 2
# 화면 캡처의 작은 글자는 PNG로 남기고, 이보다 큰 사진은 JPEG로 바꾼다.
MAX_PNG_BYTES = 3 * 1024 * 1024
# 겹쳐 그리는 단계마다 사진 전체를 다시 훑는다. 보통의 점진적 JPEG는 10단계 안팎이다.
MAX_JPEG_SCANS = 50
# 작은 ZIP이 서버 메모리와 작업 스레드를 붙잡지 못하게 압축을 푼 크기와 읽는 양을 제한한다.
MAX_UNZIPPED = 100 * 1024 * 1024
MAX_ENTRIES = 5_000
# 요소와 속성을 합친 수. 이름이 모두 다른 속성은 해석기의 메모리에 계속 쌓인다.
MAX_XML_ITEMS = 2_000_000
MAX_DEPTH = 256
MAX_TAG_BYTES = 4 * 1024 * 1024

_BREAKS = re.compile(r"(?:[\t\r\n]|_x00(?:09|0[AaDd])_)+")
_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1a\x1c-\x1f]")
# 압축한 화소 안의 0xFF 뒤에는 0이나 재시작 번호가 온다.
_JPEG_MARKER = re.compile(rb"\xff([^\x00\xd0-\xd7\xff])")
_MAIN_PARTS = {
    DOCX: (DOCX + ".main+xml", "word/document.xml"),
    XLSX: (XLSX + ".main+xml", "xl/workbook.xml"),
}
_WORD = (
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://purl.oclc.org/ooxml/wordprocessingml/main",
)
_SHEET = (
    "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "http://purl.oclc.org/ooxml/spreadsheetml/main",
)
_COMPATIBILITY = "http://schemas.openxmlformats.org/markup-compatibility/2006"
# openpyxl의 기본 서식 표에는 한국어 Excel이 쓰는 날짜 서식이 없다.
_LOCAL_DATES = {*range(27, 37), *range(50, 59)}


def _tags(spaces: tuple[str, ...], *names: str) -> dict[str, str]:
    return {f"{space} {name}": name for space in spaces for name in names}


_WORD_TAGS = _tags(_WORD, "t", "tab", "br", "cr", "p", "tr", "tc", "moveFrom")
_WORD_TAGS[f"{_COMPATIBILITY} Fallback"] = "Fallback"
_SHEET_TAGS = _tags(_SHEET, "row", "c", "v", "t", "rPh", "si")
_BOOK_TAGS = _tags(_SHEET, "workbookPr", "sheet", "numFmt", "cellXfs", "xf")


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
            text.truncated = True
    return "".join(text.parts), text.truncated


class _Full(Exception):
    """한도에 닿아 나머지는 읽지 않는다. 뒤를 잘랐다고 알린다."""


class _Found(Exception):
    """필요한 곳까지 모두 읽었다."""


class _Text:
    def __init__(self):
        self.parts: list[str] = []
        self.left = MAX_TEXT_CHARS
        self.truncated = False

    def add(self, piece: str) -> None:
        self.parts.append(piece[: self.left])
        if len(piece) > self.left:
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
    if jpeg and _jpeg_scans(data) > MAX_JPEG_SCANS:
        raise FileProblem("unreadable")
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


def _jpeg_scans(data: bytes) -> int:
    """첫 사진의 스캔 수. 휴대폰은 뒤에 동영상이나 다른 사진을 붙이므로 전체에서 세지 않는다."""
    scans, at = 0, 2
    while marker := _JPEG_MARKER.search(data, at):
        at, kind = marker.end(), marker[1][0]
        if kind == 0xD9:
            break
        if kind == 0x01:
            continue
        scans += kind == 0xDA
        at += int.from_bytes(data[at : at + 2])
    return scans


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
def _package(media_type: str, data: bytes) -> Iterator[tuple["_Xml", str]]:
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
        xml = _Xml(package)
        yield xml, _main_part(xml, *_MAIN_PARTS[media_type])


def _main_part(xml: "_Xml", content_type: str, usual: str) -> str:
    found = []

    def start(name: str, attributes: dict[str, str]) -> None:
        if attributes.get("ContentType") == content_type:
            # 확장자 전체에 본문 형식을 지정한 파일에는 위치가 없다.
            found.append(attributes.get("PartName", usual).lstrip("/"))

    if "[Content_Types].xml" not in xml.names:
        raise FileProblem("unsupported")
    xml.read("[Content_Types].xml", start)
    if not found:
        raise FileProblem("unsupported")
    return found[0]


class _Xml:
    """XML을 트리로 펼치지 않고 앞에서부터 읽는다. 여러 부분을 읽어도 요소와 속성의 수를 합쳐서 제한한다."""

    def __init__(self, package: ZipFile):
        self.package = package
        self.names = set(package.namelist())
        self.left = MAX_XML_ITEMS

    def read(
        self,
        part: str,
        start: Callable[[str, dict[str, str]], None],
        end: Callable[[str], None] | None = None,
        text: Callable[[str], None] | None = None,
    ) -> None:
        depth = silent = 0

        def refuse(*_) -> None:
            raise FileProblem("unreadable")  # Office는 DTD와 엔티티 정의를 쓰지 않는다.

        def opened(name: str, attributes: dict[str, str]) -> None:
            nonlocal depth, silent
            depth += 1
            silent = 0
            self.left -= 1 + len(attributes)
            if self.left < 0:
                raise _Full
            if depth > MAX_DEPTH:
                refuse()
            start(name, attributes)

        def closed(name: str) -> None:
            nonlocal depth
            depth -= 1
            if end:
                end(name)

        def written(data: str) -> None:
            nonlocal silent
            silent = 0
            if text:
                text(data)

        parser = expat.ParserCreate(namespace_separator=" ")
        parser.buffer_text = True
        parser.StartDoctypeDeclHandler = refuse
        parser.StartElementHandler = opened
        parser.EndElementHandler = closed
        parser.CharacterDataHandler = written
        with self.package.open(part) as stream:
            try:
                while chunk := stream.read(65536):
                    # 태그 하나는 끝날 때까지 메모리에 모인다. 속성을 수백만 개 적은 태그를 막는다.
                    silent += len(chunk)
                    if silent > MAX_TAG_BYTES:
                        refuse()
                    parser.Parse(chunk)
                parser.Parse(b"", True)
            except _Found:
                pass


def _docx(data: bytes, text: _Text) -> None:
    with _package(DOCX, data) as (xml, main):
        folder = main.rpartition("/")[0]
        notes = [f"{folder}/{name}.xml" for name in ("footnotes", "endnotes")]
        for part in (main, *(name for name in notes if name in xml.names)):
            word = _Word(text)
            xml.read(part, word.start, word.end, word.text)


class _Word:
    """문서에 보이는 순서대로 읽는다. 표는 한 행을 한 줄로 쓰고 칸을 |로 나눈다."""

    # 글상자는 옛 형식의 사본을, 옮긴 글은 원래 자리의 글을 함께 담고 있다.
    copies = ("Fallback", "moveFrom")

    def __init__(self, out: _Text):
        self.out = out
        self.reading = False
        self.hidden = 0
        # 열린 행마다 지금까지 나온 칸의 수. 표 안의 표도 있다.
        self.cells: list[int] = []

    def start(self, name: str, attributes: dict[str, str]) -> None:
        tag = _WORD_TAGS.get(name)
        if tag in self.copies:
            self.hidden += 1
        if tag is None or self.hidden:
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
        tag = _WORD_TAGS.get(name)
        if tag in self.copies:
            self.hidden -= 1
        elif tag is None or self.hidden:
            return
        elif tag == "t":
            self.reading = False
        elif tag == "p":
            self.out.add(" " if self.cells else "\n")
        elif tag == "tr" and self.cells:
            self.cells.pop()
            self.out.add("\n")

    def text(self, data: str) -> None:
        if self.reading and not self.hidden:
            self.out.add(data)


def _xlsx(data: bytes, text: _Text) -> None:
    with _package(XLSX, data) as (xml, main):
        try:
            book = _Book(xml, main)
        except _Full:
            raise FileProblem("too_large") from None
        table = _Table(book)
        try:
            for title, part in book.sheets:
                table.add(f"[시트: {_line(title)}]\n")
                table.column = 0
                xml.read(part, table.start, table.end, table.text)
        except _Full:
            text.truncated = True
        # 셀에는 문자열의 번호만 있다. 앞에서 고른 셀이 쓰는 문자열까지만 읽는다.
        strings = _Strings({piece for piece in table.pieces if isinstance(piece, int)})
        if strings.wanted and book.strings:
            xml.left = MAX_XML_ITEMS
            try:
                xml.read(book.strings, strings.start, strings.end, strings.text)
            except _Full:
                text.truncated = True
        for piece in table.pieces:
            text.add(strings.found.get(piece, "") if isinstance(piece, int) else piece)


class _Book:
    """시트의 순서와 위치, 날짜 서식.

    openpyxl로 통합 문서를 열면 공유 문자열과 서식을 모두 객체로 만들고, 떨어진 셀 하나에도 한 행을
    채운다. 작은 파일이 작업 스레드를 몇 분씩 붙잡을 수 있어 날짜 서식을 해석할 때만 쓴다.
    """

    def __init__(self, xml: _Xml, main: str):
        self.sheets: list[tuple[str, str]] = []
        self.strings: str | None = None
        self.formats: list[str] = []
        self.codes: dict[str, str] = {}
        self.dates: dict[str, str | None] = {}
        self.from_1904 = False
        self._styling = False
        self._listed: list[tuple[str, str]] = []
        links: dict[str, tuple[str, str]] = {}
        folder, _, file = main.rpartition("/")

        def link(name: str, attributes: dict[str, str]) -> None:
            target = attributes.get("Target", "")
            part = target[1:] if target.startswith("/") else normpath(join(folder, target))
            if name.endswith(" Relationship") and part in xml.names:
                kind = attributes.get("Type", "").rpartition("/")[2]
                links[attributes.get("Id", "")] = kind, part

        xml.read(main, self.start)
        xml.read(f"{folder}/_rels/{file}.rels", link)
        kinds = dict(links.values())
        self.strings = kinds.get("sharedStrings")
        if "styles" in kinds:
            xml.read(kinds["styles"], self.start, self.end)
        seen = set()
        for title, relation in self._listed:
            kind, part = links.get(relation, ("", ""))
            # 같은 시트를 여러 번 적어 읽는 양을 늘리지 못하게 한다.
            if kind == "worksheet" and part not in seen:
                seen.add(part)
                self.sheets.append((title, part))
        if not self.sheets:
            raise FileProblem("unreadable")

    def start(self, name: str, attributes: dict[str, str]) -> None:
        tag = _BOOK_TAGS.get(name)
        if tag == "sheet":
            relation = next((value for key, value in attributes.items() if key.endswith(" id")), "")
            self._listed.append((attributes.get("name", ""), relation))
        elif tag == "workbookPr":
            self.from_1904 = attributes.get("date1904") in ("1", "true")
        elif tag == "numFmt":
            self.codes.setdefault(attributes.get("numFmtId", ""), attributes.get("formatCode", ""))
        elif tag == "cellXfs":
            self._styling = True
        elif tag == "xf" and self._styling:
            self.formats.append(attributes.get("numFmtId", "0"))

    def end(self, name: str) -> None:
        if _BOOK_TAGS.get(name) == "cellXfs":
            self._styling = False

    def _date_kind(self, style: str) -> str | None:
        from openpyxl.styles.numbers import BUILTIN_FORMATS, is_date_format, is_timedelta_format

        if not style.isdecimal() or len(style) > 7 or int(style) >= len(self.formats):
            return None
        number = self.formats[int(style)]
        code = self.codes.get(number)
        if code is None and number.isdecimal() and len(number) < 4:
            if int(number) in _LOCAL_DATES:
                return "date"
            code = BUILTIN_FORMATS.get(int(number))
        # Excel의 서식은 255자까지다.
        if code is None or len(code) > 255 or not is_date_format(code):
            return None
        return "duration" if is_timedelta_format(code) else "date"

    def number(self, raw: str, style: str) -> str:
        from openpyxl.utils.datetime import CALENDAR_MAC_1904, WINDOWS_EPOCH, from_excel

        try:
            value = float(raw) if set(raw) & set(".eE") else int(raw)
        except ValueError:
            return raw
        if style not in self.dates:
            self.dates[style] = self._date_kind(style)
        if kind := self.dates[style]:
            epoch = CALENDAR_MAC_1904 if self.from_1904 else WINDOWS_EPOCH
            try:
                moment = str(from_excel(value, epoch, timedelta=kind == "duration"))
            except (OverflowError, ValueError):
                return raw  # 날짜로 바꿀 수 없는 값은 숫자 그대로 보여 준다.
            return moment.removesuffix(" 00:00:00")
        return str(value)


class _Table:
    """시트의 셀을 순서대로 모은다. 공유 문자열은 번호(int)로 두고 나중에 채운다."""

    def __init__(self, book: _Book):
        self.book = book
        self.pieces: list[str | int] = []
        self.size = 0
        self.column = 0
        # 이 행에서 마지막으로 쓴 칸. 0이면 아직 빈 행이다.
        self.last = 0
        self.kind = "n"
        self.style = "0"
        self.value: list[str] = []
        self.length = 0
        self.reading = False
        self.phonetic = False

    def add(self, piece: str) -> None:
        self.pieces.append(piece)
        self.size += len(piece)
        if self.size > MAX_TEXT_CHARS:
            raise _Full

    def start(self, name: str, attributes: dict[str, str]) -> None:
        tag = _SHEET_TAGS.get(name)
        if tag == "c":
            self.column = _column(attributes.get("r", "")) or self.column + 1
            self.kind = attributes.get("t", "n")
            self.style = attributes.get("s", "0")
            self.value = []
            self.length = 0
        elif tag == "v" or tag == "t" and not self.phonetic:
            self.reading = True
        elif tag == "rPh":
            self.phonetic = True
        elif tag == "row":
            self.column = self.last = 0

    def text(self, data: str) -> None:
        # 한 셀이 한도보다 길면 뒤는 어차피 보내지 않는다.
        if self.reading and self.length <= MAX_TEXT_CHARS:
            self.value.append(data)
            self.length += len(data)

    def end(self, name: str) -> None:
        tag = _SHEET_TAGS.get(name)
        if tag in ("v", "t"):
            self.reading = False
        elif tag == "rPh":
            self.phonetic = False
        elif tag == "c" and self.value:
            self._cell("".join(self.value))
        elif tag == "row" and self.last:
            self.last = 0
            self.add("\n")

    def _cell(self, raw: str) -> None:
        # 빈 셀은 쓰지 않고, 값이 있는 셀 앞에 건너뛴 칸만큼 탭을 둔다.
        gap = self.column - self.last if self.last else self.column - 1
        self.add("\t" * max(gap, 0))
        self.last = self.column
        if self.kind == "s":
            if raw.isdecimal() and len(raw) < 9:
                self.pieces.append(int(raw))
        elif self.kind == "b":
            self.add("TRUE" if raw == "1" else "FALSE")
        elif self.kind == "n":
            self.add(self.book.number(raw, self.style))
        elif self.kind == "d":
            self.add(raw.replace("T", " ").removesuffix(" 00:00:00"))
        else:
            self.add(_line(raw))


class _Strings:
    """공유 문자열 가운데 필요한 번호만 읽는다."""

    def __init__(self, wanted: set[int]):
        self.wanted = wanted
        self.last = max(wanted, default=-1)
        self.found: dict[int, str] = {}
        self.index = -1
        self.value: list[str] = []
        self.length = 0
        self.reading = False
        self.phonetic = False

    def start(self, name: str, attributes: dict[str, str]) -> None:
        tag = _SHEET_TAGS.get(name)
        if tag == "si":
            self.index += 1
            self.value = []
            self.length = 0
        elif tag == "t":
            self.reading = not self.phonetic and self.index in self.wanted
        elif tag == "rPh":
            self.phonetic = True

    def text(self, data: str) -> None:
        if self.reading and self.length <= MAX_TEXT_CHARS:
            self.value.append(data)
            self.length += len(data)

    def end(self, name: str) -> None:
        tag = _SHEET_TAGS.get(name)
        if tag == "t":
            self.reading = False
        elif tag == "rPh":
            self.phonetic = False
        elif tag == "si":
            if self.value:
                self.found[self.index] = _line("".join(self.value))
            if self.index >= self.last:
                raise _Found


def _column(reference: str) -> int:
    """XFD12를 16384로 바꾼다. 읽을 수 없으면 0이다."""
    letters = reference.rstrip("0123456789")
    if not 1 <= len(letters) <= 3 or not letters.isascii() or not letters.isupper():
        return 0
    number = 0
    for letter in letters:
        number = number * 26 + ord(letter) - 64
    return number if number <= 16_384 else 0


def _line(text: str) -> str:
    # 한 셀은 한 줄에 쓴다. Excel은 줄 바꿈을 _x000D_로 적기도 한다.
    return _BREAKS.sub(" ", text)
