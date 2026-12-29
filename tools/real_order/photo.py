"""동의한 JPEG의 인쇄된 상품명·모델명만 로컬에서 대조한다. 사진으로 상태를 판정하지 않는다."""

import asyncio
import re
import unicodedata
from contextlib import suppress
from io import BytesIO

# 숫자만 있는 바코드, 수량, 크기 표시는 상품을 식별하는 근거가 아니다.
_MODEL = re.compile(r"(?<![a-z0-9])([a-z]{2,8})-?(\d{3,10}[a-z]{0,3})(?![a-z0-9])")


def _pixels(data: bytes) -> bytes | None:
    if len(data) > 128 * 1024 or not data.startswith(b"\xff\xd8"):
        return None
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(BytesIO(data), formats=("JPEG",)) as image:
            if min(image.size) < 32 or max(image.size) > 2048:
                return None
            # OCR에는 파일 대신 흑백 픽셀만 전달한다. 원본의 EXIF, 주석, 뒤에 붙인 내용은 버린다.
            image.thumbnail((1024, 1024))
            out = BytesIO()
            image.convert("L").save(out, "PPM")
            return out.getvalue()
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        return None


async def _read_label(pixels: bytes, language: str) -> list[str]:
    try:
        process = await asyncio.create_subprocess_exec(
            "/usr/bin/tesseract",
            "stdin",
            "stdout",
            "-l",
            language,
            "tsv",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={"OMP_THREAD_LIMIT": "1"},
        )
    except OSError:
        return []
    try:
        async with asyncio.timeout(6):
            output, _ = await process.communicate(pixels)
    except TimeoutError:
        return []
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()
    if process.returncode != 0:
        return []

    # 단어 하나라도 확신이 낮은 행은 일부만 조합해 다른 상품명으로 읽지 않는다.
    lines: dict[str, list[str]] = {}
    uncertain = set()
    try:
        for row in output.decode("utf-8").splitlines():
            columns = row.split("\t", 11)
            if len(columns) != 12 or columns[0] != "5":
                continue
            key = ":".join(columns[1:5])
            if not 85 <= float(columns[10]) <= 100:
                uncertain.add(key)
            lines.setdefault(key, []).append(columns[11])
    except ValueError:
        return []
    return [" ".join(words) for key, words in lines.items() if key not in uncertain]


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip().casefold()


async def match_label(data: bytes, product: str) -> bool | None:
    title = _normalize(product)
    if not title or not (pixels := _pixels(data)):
        return None
    language = "kor+eng" if re.search("[가-힣]", title) else "eng"
    labels = [_normalize(line) for line in await _read_label(pixels, language)]
    expected = set(_MODEL.findall(title))
    if len(expected) == 1:
        ((prefix, suffix),) = expected
        seen = {code for line in labels for name, code in _MODEL.findall(line) if name == prefix}
        if len(seen) == 1:
            return suffix in seen
        return None
    # 모델 번호가 없는 경우에는 충분히 긴 상품명 전체가 한 행에 있어야 한다.
    if not expected and sum(char.isalpha() for char in title) >= 6:
        name = "".join(title.split())
        if any(name == "".join(line.split()) for line in labels):
            return True
    return None
