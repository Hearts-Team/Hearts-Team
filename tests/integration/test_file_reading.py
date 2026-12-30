"""첨부 파일의 내용 검사와 글 추출. 시험 파일은 모두 코드로 만든 가상 자료다."""

import logging
import random
import re
import time
from datetime import datetime, timedelta
from io import BytesIO
from zipfile import ZIP_BZIP2, ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import Workbook, load_workbook
from PIL import Image, PngImagePlugin
from pypdf import PdfWriter

from app.contracts.files import (
    DOCX,
    MAX_FILE_BYTES,
    MAX_PDF_PAGES,
    MAX_TEXT_CHARS,
    XLSX,
    FileKind,
    FileProblem,
)
from app.integration import file_reading
from app.integration.file_reading import prepare, read_text

WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
COMPATIBILITY = "http://schemas.openxmlformats.org/markup-compatibility/2006"
ORIENTATION, MAKER, GPS = 0x0112, 0x010F, 0x8825


def refused(code, call, *args):
    with pytest.raises(FileProblem) as caught:
        call(*args)
    assert caught.value.code == code
    # 서버가 오류를 기록해도 해석기가 본 내용이 이어지지 않는다.
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ or caught.value.__context__ is None


def saved(image, name, **options):
    output = BytesIO()
    image.save(output, name, **options)
    return output.getvalue()


def opened(prepared):
    image = Image.open(BytesIO(prepared.data))
    image.load()
    return image


def noise(size, mode="RGB"):
    count = size[0] * size[1] * len(mode)
    return Image.frombytes(mode, size, random.Random(1).randbytes(count))


def pdf(pages=1, password=None):
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    if password:
        writer.encrypt(password)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def package(parts, compression=ZIP_DEFLATED):
    output = BytesIO()
    with ZipFile(output, "w", compression) as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
    return output.getvalue()


def types(media_type, part):
    return (
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        f'<Override PartName="/{part}" ContentType="{media_type}.main+xml"/></Types>'
    )


def docx(body, *, part="word/document.xml", prolog="", compression=ZIP_DEFLATED, **parts):
    document = (
        f'{prolog}<w:document xmlns:w="{WORD}" xmlns:mc="{COMPATIBILITY}">'
        f"<w:body>{body}</w:body></w:document>"
    )
    extra = {f"word/{name}.xml": content for name, content in parts.items()}
    return package({"[Content_Types].xml": types(DOCX, part), part: document, **extra}, compression)


def paragraph(text):
    return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"


def xlsx(**sheets):
    book = Workbook()
    book.remove(book.active)
    for title, rows in sheets.items():
        sheet = book.create_sheet(title)
        for row in rows:
            sheet.append(row)
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def workbook(
    rows="", strings="", styles="", properties="", sheets='<sheet name="표" r:id="rId1"/>'
):
    """Excel이 쓰는 XML. openpyxl은 공유 문자열을 만들지 않아 직접 적는다."""
    main = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    links = "".join(
        f'<Relationship Id="rId{number}" Type="{office}/{kind}" Target="{target}"/>'
        for number, kind, target in (
            (1, "worksheet", "worksheets/sheet1.xml"),
            (2, "sharedStrings", "/xl/sharedStrings.xml"),
            (3, "styles", "styles.xml"),
        )
    )
    relations = "http://schemas.openxmlformats.org/package/2006/relationships"
    return package(
        {
            "[Content_Types].xml": types(XLSX, "xl/workbook.xml"),
            "xl/workbook.xml": f'<workbook {main} xmlns:r="{office}"><workbookPr {properties}/>'
            f"<sheets>{sheets}</sheets></workbook>",
            "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{relations}">{links}</Relationships>',
            "xl/worksheets/sheet1.xml": f"<worksheet {main}><sheetData>{rows}</sheetData></worksheet>",
            "xl/sharedStrings.xml": f"<sst {main}>{strings}</sst>",
            "xl/styles.xml": f"<styleSheet {main}>{styles}</styleSheet>",
        }
    )


def replaced(data, name, content):
    with ZipFile(BytesIO(data)) as archive:
        parts = {entry: archive.read(entry) for entry in archive.namelist()}
    return package({**parts, name: content(parts[name])})


def test_photo_is_turned_upright_and_loses_location_and_device():
    exif = Image.Exif()
    exif[ORIENTATION], exif[MAKER] = 6, "fictional-camera"
    exif.get_ifd(GPS)[1] = "N"
    photo = Image.new("RGB", (400, 200), "blue")
    photo.paste("red", (0, 0, 200, 200))
    source = saved(photo, "JPEG", exif=exif, comment=b"private-note", icc_profile=b"private-icc")
    assert Image.open(BytesIO(source)).getexif().get_ifd(GPS)

    prepared = prepare("image/jpeg", source)
    image = opened(prepared)
    assert (prepared.kind, prepared.media_type) == (FileKind.IMAGE, "image/jpeg")
    # 시계 방향으로 90도 돌리면 왼쪽의 빨간색이 위로 간다.
    assert image.size == (200, 400)
    red, _, blue = image.getpixel((100, 50))
    assert red > 200 and blue < 60
    assert not image.getexif()
    assert {"exif", "icc_profile", "comment"}.isdisjoint(image.info)
    for private in (b"fictional-camera", b"private-note", b"private-icc", b"Exif"):
        assert private not in prepared.data


def test_png_and_webp_metadata_is_removed_and_orientation_applied():
    exif = Image.Exif()
    exif[ORIENTATION] = 8
    text = PngImagePlugin.PngInfo()
    text.add_text("Comment", "private-note")
    drawing = Image.new("RGB", (30, 10), "white")
    for name, options in (("PNG", {"pnginfo": text}), ("WEBP", {"lossless": True})):
        prepared = prepare(f"image/{name.lower()}", saved(drawing, name, exif=exif, **options))
        assert opened(prepared).size == (10, 30)
        assert not opened(prepared).getexif() and "Comment" not in opened(prepared).info
        assert b"private-note" not in prepared.data


def test_large_photo_is_reduced_and_its_real_type_is_kept():
    # 앱이 알린 형식과 달라도 사진이면 내용으로 판단한다.
    prepared = prepare("image/png", saved(Image.new("RGB", (5000, 2500), "green"), "JPEG"))
    assert prepared.media_type == "image/jpeg"
    assert opened(prepared).format == "JPEG" and opened(prepared).size == (2048, 1024)


def test_captures_and_transparency_stay_png_but_photos_become_jpeg(monkeypatch):
    capture = Image.new("RGBA", (300, 600), (250, 250, 250, 255))
    assert opened(prepare("image/png", saved(capture, "PNG"))).mode == "RGB"
    assert prepare("image/png", saved(capture, "PNG")).media_type == "image/png"

    logo = Image.new("RGBA", (40, 40), (0, 0, 0, 0))
    logo.paste((255, 0, 0, 255), (0, 0, 20, 40))
    kept = prepare("image/webp", saved(logo, "WEBP", lossless=True))
    assert kept.media_type == "image/png" and opened(kept).getpixel((30, 5))[3] == 0
    palette = logo.convert("P")
    palette.info["transparency"] = palette.getpixel((30, 5))
    assert opened(prepare("image/png", saved(palette, "PNG"))).getpixel((30, 5))[3] == 0

    monkeypatch.setattr(file_reading, "MAX_PNG_BYTES", 10)
    flat = prepare("image/png", saved(logo, "PNG"))
    assert flat.media_type == "image/jpeg"
    assert min(opened(flat).getpixel((35, 5))) > 240


def test_photo_like_png_and_other_color_modes():
    assert prepare("image/png", saved(noise((1400, 1400)), "PNG")).media_type == "image/jpeg"
    cmyk = prepare("image/jpeg", saved(Image.new("CMYK", (20, 20)), "JPEG"))
    assert opened(cmyk).mode == "RGB"
    scan = Image.new("I;16", (20, 20), 32768)
    assert 126 <= opened(prepare("image/png", saved(scan, "PNG"))).getpixel((5, 5)) <= 129


def test_oversized_and_broken_images(monkeypatch):
    photo = saved(noise((64, 64)), "JPEG")
    refused("unreadable", prepare, "image/jpeg", photo[: len(photo) // 2])
    refused("unsupported", prepare, "image/jpeg", saved(Image.new("RGB", (5, 5)), "GIF"))
    refused("unsupported", prepare, "image/png", b"plain text")
    # 펼치기 전에 머리말의 크기로 거절한다.
    huge = saved(Image.new("1", (6000, 6000)), "PNG")
    assert len(huge) < 10_000
    refused("too_large", prepare, "image/png", huge)
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    refused("too_large", prepare, "image/png", huge)


def test_jpeg_with_endless_scans_is_refused():
    output = BytesIO()
    noise((64, 64)).save(output, "JPEG", progressive=True)
    photo = output.getvalue()
    assert prepare("image/jpeg", photo)
    # 스캔마다 사진 전체를 다시 그리므로 343KB 사진 하나가 1분을 넘긴다.
    last = photo[photo.rindex(b"\xff\xda") : -2]
    refused("unreadable", prepare, "image/jpeg", photo[:-2] + last * 60 + b"\xff\xd9")
    # 사진 뒤에 붙은 동영상 같은 자료는 스캔으로 세지 않는다.
    assert prepare("image/jpeg", photo + b"\xff\xda\x00\x02" * 60)


def test_pdf_pages_and_password(caplog):
    data = pdf(3)
    prepared = prepare("application/pdf", data)
    assert (prepared.kind, prepared.pages) == (FileKind.PDF, 3)
    assert prepared.data == data
    assert prepare("application/pdf", pdf(MAX_PDF_PAGES)).pages == MAX_PDF_PAGES
    refused("too_long", prepare, "application/pdf", pdf(MAX_PDF_PAGES + 1))
    refused("locked", prepare, "application/pdf", pdf(password="fictional"))
    refused("unreadable", prepare, "application/pdf", pdf(0))
    refused("unsupported", prepare, "application/pdf", saved(Image.new("RGB", (5, 5)), "JPEG"))
    with caplog.at_level(logging.WARNING):
        refused("unreadable", prepare, "application/pdf", b"%PDF-1.7\nprivate-note")
    assert not caplog.records


def test_docx_keeps_document_order_tables_and_notes():
    cell = "<w:tc>{}</w:tc>".format
    body = (
        '<w:p><w:pPr><w:tabs><w:tab w:val="left" w:pos="720"/></w:tabs></w:pPr>'
        "<w:r><w:t>제1조</w:t><w:tab/><w:t>목적</w:t></w:r></w:p>"
        f"<w:tbl><w:tr>{cell(paragraph('항목'))}{cell(paragraph('금액'))}</w:tr>"
        f"<w:tr>{cell(paragraph('위약금'))}{cell(paragraph('10만 원'))}</w:tr></w:tbl>"
        "<w:p><w:r><w:t>끝</w:t><w:br/><w:t>줄</w:t></w:r>"
        "<w:del><w:r><w:delText>지운 글</w:delText></w:r></w:del>"
        "<w:moveFrom><w:r><w:t>옮기기 전</w:t></w:r></w:moveFrom></w:p>"
        f"<mc:AlternateContent><mc:Choice>{paragraph('글상자')}</mc:Choice>"
        f"<mc:Fallback>{paragraph('글상자')}</mc:Fallback></mc:AlternateContent>"
    )
    notes = f'<w:footnotes xmlns:w="{WORD}">{paragraph("각주 내용")}</w:footnotes>'
    data = docx(body, footnotes=notes)
    assert read_text(DOCX, data) == (
        "제1조\t목적\n항목  | 금액 \n위약금  | 10만 원 \n끝\n줄\n글상자\n각주 내용\n",
        False,
    )
    prepared = prepare(DOCX, data)
    assert (prepared.kind, prepared.media_type, prepared.data) == (FileKind.DOCUMENT, DOCX, data)


def test_docx_main_part_is_found_by_its_type():
    # 웹용 Word는 본문을 document2.xml에 두기도 한다.
    assert read_text(DOCX, docx(paragraph("본문"), part="word/document2.xml")) == ("본문\n", False)


def test_xlsx_sheets_rows_and_values():
    data = xlsx(
        예산=[
            ["항목", "금액", "날짜"],
            [],
            ["여행\n경비", 1200.5, datetime(2026, 12, 30)],
            [None, True, datetime(2026, 12, 30, 9, 30)],
        ],
        빈시트=[],
    )
    expected = (
        "[시트: 예산]\n항목\t금액\t날짜\n여행 경비\t1200.5\t2026-12-30\n"
        "\tTRUE\t2026-12-30 09:30:00\n[시트: 빈시트]\n"
    )
    assert read_text(XLSX, data) == (expected, False)
    # 표 크기를 작게 적은 파일도 모든 셀을 읽는다.
    wrong = replaced(
        data, "xl/worksheets/sheet1.xml", lambda xml: xml.replace(b'ref="A1:C4"', b'ref="A1"')
    )
    assert wrong != data and read_text(XLSX, wrong) == (expected, False)
    assert prepare(XLSX, data).kind is FileKind.DOCUMENT


def test_office_files_with_the_wrong_type_or_a_password():
    word, sheet = docx(paragraph("본문")), xlsx(표=[["값"]])
    refused("unsupported", prepare, XLSX, word)
    refused("unsupported", prepare, DOCX, sheet)
    refused("unsupported", prepare, DOCX, package({"note.txt": "글"}))
    refused("unsupported", prepare, DOCX, pdf())
    refused("unsupported", prepare, "text/plain", word)
    refused("unsupported", prepare, "application/zip", word)
    refused("unreadable", prepare, DOCX, word[: len(word) // 2])
    ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(100)
    refused("unsupported", prepare, DOCX, ole)
    refused("locked", prepare, XLSX, ole + "EncryptedPackage".encode("utf-16-le"))


@pytest.mark.parametrize("media_type", [DOCX, XLSX])
def test_zip_bombs_are_refused_before_reading(media_type, monkeypatch):
    part = {DOCX: "word/document.xml", XLSX: "xl/workbook.xml"}[media_type]
    head = {"[Content_Types].xml": types(media_type, part)}
    bomb = package({**head, part: b" " * (file_reading.MAX_UNZIPPED + 1)})
    assert len(bomb) < 200_000
    refused("too_large", prepare, media_type, bomb)
    # bzip2는 짧은 입력 하나를 한 번에 크게 풀 수 있다.
    refused("unreadable", prepare, media_type, package({**head, part: "x"}, ZIP_BZIP2))
    monkeypatch.setattr(file_reading, "MAX_ENTRIES", 10)
    crowd = {f"word/{number}.xml": "" for number in range(10)}
    refused("too_large", prepare, media_type, package({**head, **crowd}))


def test_dtd_and_entities_are_refused():
    dtd = '<!DOCTYPE w [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;">]>'
    refused("unreadable", prepare, DOCX, docx(paragraph("&b;"), prolog=dtd))
    refused("unreadable", prepare, DOCX, docx(paragraph("글"), prolog="<!-- 설명 -->" + dtd))
    book = xlsx(표=[["값"]])
    for part in ("xl/worksheets/sheet1.xml", "xl/styles.xml"):
        bad = replaced(book, part, lambda xml: dtd.encode() + re.sub(rb"^<\?.*?\?>", b"", xml))
        refused("unreadable", prepare, XLSX, bad)


def test_excel_strings_dates_and_gaps():
    """Excel이 저장하는 모양. 글자는 공유 문자열에 있고 날짜는 서식이 붙은 숫자다."""
    strings = (
        "<si><t>항목</t></si>"
        "<si><r><t>굵은 </t></r><r><t>글</t></r><rPh><t>발음</t></rPh></si>"
        "<si><t>첫 줄_x000D_\n둘째 줄</t></si>"
        "<si><t>쓰지 않는 글</t></si>"
    )
    formats = ("0", "14", "31", "164", "165", "46")
    styles = (
        '<numFmts><numFmt numFmtId="164" formatCode="yyyy&quot;년&quot; m&quot;월&quot;"/>'
        '<numFmt numFmtId="165" formatCode="#,##0&quot;원&quot;"/></numFmts>'
        '<cellStyleXfs><xf numFmtId="14"/></cellStyleXfs><cellXfs>'
        + "".join(f'<xf numFmtId="{number}"/>' for number in formats)
        + "</cellXfs>"
    )
    rows = (
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="D1" t="s"><v>1</v></c></row>'
        '<row r="2"><c r="A2" s="1"/><c r="B2" t="s"><v>2</v></c></row>'
        '<row r="3"><c r="C3"/></row>'
        + "<row>"
        + "".join(f'<c s="{style}"><v>46386.5</v></c>' for style in range(5))
        + '<c s="5"><v>1.5</v></c></row>'
        '<row><c t="b"><v>0</v></c><c t="e"><v>#N/A</v></c><c t="str"><f>A1</f><v>계산</v></c>'
        '<c t="d"><v>2026-12-30T00:00:00</v></c><c><v>0.30000000000000004</v></c>'
        '<c s="1"><v>1E+300</v></c><c t="s"><v>99</v></c></row>'
    )
    assert read_text(XLSX, workbook(rows, strings, styles)) == (
        "[시트: 표]\n항목\t\t\t굵은 글\n\t첫 줄 둘째 줄\n"
        "46386.5\t2026-12-30 12:00:00\t2026-12-30 12:00:00\t2026-12-30 12:00:00\t46386.5\t"
        "1 day, 12:00:00\n"
        "FALSE\t#N/A\t계산\t2026-12-30\t0.30000000000000004\t1E+300\t\n",
        False,
    )
    old_mac = workbook('<row><c s="1"><v>1</v></c></row>', "", styles, 'date1904="1"')
    assert "1904-01-02" in read_text(XLSX, old_mac)[0]


def test_sheets_are_read_like_openpyxl_does():
    source = random.Random(3)
    kinds = (
        lambda: None,
        lambda: source.randrange(-(10**9), 10**9),
        lambda: source.random() * 10**6,
        lambda: datetime(2026, 1, 1) + timedelta(minutes=source.randrange(10**6)),
        lambda: f"가상 값 {source.randrange(100)}",
        lambda: source.random() < 0.5,
    )
    data = xlsx(
        **{f"표{n}": [[source.choice(kinds)() for _ in range(30)] for _ in range(20)] for n in "12"}
    )
    book = load_workbook(BytesIO(data), read_only=True, data_only=True)
    lines = []
    for sheet in book.worksheets:
        lines.append(f"[시트: {sheet.title}]")
        for row in sheet.iter_rows(values_only=True):
            cells = ["" if value is None else str(value) for value in row]
            cells = [cell.upper() if cell in ("True", "False") else cell for cell in cells]
            lines.append("\t".join(cells).rstrip("\t").replace(" 00:00:00", ""))
    assert read_text(XLSX, data) == ("\n".join(lines) + "\n", False)


def test_wide_sheet_is_read():
    row = "<row>" + "".join(f"<c><v>{column}</v></c>" for column in range(3000)) + "</row>"
    text, truncated = read_text(XLSX, workbook(row * 3))
    assert not truncated and len(text.splitlines()) == 4
    assert text.splitlines()[3].split("\t") == [str(column) for column in range(3000)]


def test_far_cells_do_not_hold_a_worker():
    # 빈 셀 하나에 앞의 16,383칸까지 채우면 68KB 파일이 1분을 넘긴다.
    rows = "".join(f'<row r="{n}"><c r="XFD{n}" s="1"/></row>' for n in range(1, 200_001))
    data = workbook(rows + '<row r="99999999999"><c r="B1"><v>7</v></c></row>')
    began = time.monotonic()
    assert read_text(XLSX, data) == ("[시트: 표]\n\t7\n", False)
    assert time.monotonic() - began < 10


@pytest.mark.parametrize(
    ("rows", "strings"),
    [
        ("<row>" + "<c/>" * 3000 + "</row>", ""),
        ('<row><c r="A1"/></row>' * 3000, ""),
        ('<row><c t="s"><v>2999</v></c></row>', "<si><t/></si>" * 3000),
    ],
    ids=["cells", "rows", "strings"],
)
def test_reading_stops_at_the_xml_limit(rows, strings, monkeypatch):
    data = workbook('<row><c t="inlineStr"><is><t>앞</t></is></c></row>' + rows, strings)
    assert not read_text(XLSX, data)[1]
    monkeypatch.setattr(file_reading, "MAX_XML_ITEMS", 1000)
    text, truncated = read_text(XLSX, data)
    assert text.startswith("[시트: 표]\n앞\n") and truncated


def test_repeated_references_do_not_multiply_the_work(monkeypatch):
    sheets = '<sheet name="표" r:id="rId1"/>' * 500
    text, truncated = read_text(XLSX, workbook("<row><c><v>1</v></c></row>", sheets=sheets))
    assert (text, truncated) == ("[시트: 표]\n1\n", False)
    # 긴 문자열 하나를 여러 셀이 써도 한도만큼만 모은다.
    long = workbook('<row><c t="s"><v>0</v></c></row>' * 5000, f"<si><t>{'가' * 100_000}</t></si>")
    text, truncated = read_text(XLSX, long)
    assert len(text) == MAX_TEXT_CHARS and truncated
    monkeypatch.setattr(file_reading, "MAX_XML_ITEMS", 100)
    refused(
        "too_large", prepare, XLSX, workbook("", styles="<cellXfs>" + "<xf/>" * 200 + "</cellXfs>")
    )
    empty = docx(paragraph("앞") + "<w:b/>" * 500)
    assert read_text(DOCX, empty) == ("앞\n", True)


def test_deep_and_endless_tags_are_refused(monkeypatch):
    refused("unreadable", prepare, DOCX, docx("<w:r>" * 300 + "</w:r>" * 300))
    monkeypatch.setattr(file_reading, "MAX_TAG_BYTES", 100_000)
    attributes = " ".join(f'a{number}=""' for number in range(50_000))
    refused("unreadable", prepare, DOCX, docx(f"<w:r {attributes}/>"))
    assert prepare(DOCX, docx(paragraph("가" * 200_000)))


@pytest.mark.parametrize("media_type", ["text/plain", "text/markdown", "text/csv"])
def test_text_encodings(media_type):
    for data in ("이름,값\r\n가,1".encode("utf-8-sig"), "이름,값\r\n가,1".encode("cp949")):
        assert read_text(media_type, data) == ("이름,값\n가,1", False)
        prepared = prepare(media_type, data)
        assert (prepared.media_type, prepared.data) == (media_type, data)
    refused("unsupported", prepare, media_type, b"abc\x00def")
    refused("unsupported", prepare, media_type, bytes(range(128, 256)))
    refused("unsupported", prepare, media_type, saved(noise((8, 8)), "PNG"))


def test_long_text_is_cut_and_reported():
    long = "가" * (MAX_TEXT_CHARS + 5)
    assert read_text("text/plain", long.encode()) == (long[:MAX_TEXT_CHARS], True)
    assert read_text("text/plain", long[5:].encode()) == (long[5:], False)
    for media_type, data in ((DOCX, docx(paragraph(long))), (XLSX, xlsx(표=[["나" * 30_000] * 9]))):
        text, truncated = read_text(media_type, data)
        assert len(text) == MAX_TEXT_CHARS and truncated


def test_empty_and_oversized_bodies():
    refused("unreadable", prepare, "text/plain", b"")
    refused("too_large", prepare, "text/plain", b"a" * (MAX_FILE_BYTES + 1))
    refused("unsupported", prepare, "video/mp4", b"data")
    # 글이 없는 문서는 손상된 파일이 아니다.
    assert read_text(DOCX, docx("<w:p/>")) == ("\n", False)
