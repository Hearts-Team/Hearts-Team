"""첨부 파일의 내용 검사와 글 추출. 시험 파일은 모두 코드로 만든 가상 자료다."""

import logging
import random
import re
from datetime import datetime
from io import BytesIO
from zipfile import ZIP_BZIP2, ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import Workbook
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
    assert len(bomb) < 100_000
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


def test_sheets_that_expand_in_memory_are_bounded(monkeypatch):
    book = xlsx(표=[["값"] * 3] * 30)
    monkeypatch.setattr(file_reading, "MAX_SHEET_ELEMENTS", 50)
    refused("too_large", prepare, XLSX, book)
    monkeypatch.undo()
    monkeypatch.setattr(file_reading, "MAX_TREE_ELEMENTS", 5)
    refused("too_large", prepare, XLSX, book)
    monkeypatch.undo()

    # 마지막 행 번호만 크게 적은 표도 빈 행을 끝없이 만들지 않는다.
    monkeypatch.setattr(file_reading, "MAX_SHEET_ROWS", 100)
    far = replaced(
        xlsx(표=[["첫 줄"], ["먼 줄"]]),
        "xl/worksheets/sheet1.xml",
        lambda xml: xml.replace(b'<row r="2"', b'<row r="99999999999"').replace(
            b'r="A2"', b'r="A99999999999"'
        ),
    )
    text, truncated = read_text(XLSX, far)
    assert text == "[시트: 표]\n첫 줄\n" and truncated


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
