"""Каталог тестовых и атакующих файлов (раздел 9.3), собирается в памяти при запуске тестов.

Опасные образцы безопасны по размеру: zip-бомба сжимается до сотен килобайт, а EICAR
хранится в base64 (app.adapters.memory.eicar_bytes).
"""

import io
import zipfile

from app.adapters.memory import eicar_bytes
from pptx import Presentation

CONTENT_TYPES_DOCX = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" '
    'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-'
    'officedocument.wordprocessingml.document.main+xml"/>'
    "</Types>"
)
RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
    'relationships/officeDocument" Target="word/document.xml"/></Relationships>'
)
DOCUMENT_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    "<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
)


def pptx_bytes(slides: int = 2) -> bytes:
    prs = Presentation()
    for number in range(slides):
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = f"Слайд {number + 1}"
    buffer = io.BytesIO()
    prs.save(buffer)
    return buffer.getvalue()


def docx_bytes(text: str = "Отчёт за год", document_xml: str | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", CONTENT_TYPES_DOCX)
        zf.writestr("_rels/.rels", RELS)
        zf.writestr("word/document.xml", document_xml or DOCUMENT_XML.format(text=text))
    return buffer.getvalue()


def pdf_bytes(body: bytes = b"BT /F1 12 Tf (Hello) Tj ET") -> bytes:
    return b"%PDF-1.7\n1 0 obj << >> stream\n" + body + b"\nendstream endobj\n%%EOF\n"


PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
    b"\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00"
    b"\x00\x00\x00IEND\xaeB`\x82"
)
JPG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
HTML_BYTES = "<!DOCTYPE html><html lang='ru'><body><h1>Отчёт</h1></body></html>".encode()


def with_extra_entries(base: bytes, entries: dict[str, bytes | str], flag_bits: int = 0) -> bytes:
    """Копия zip-архива с добавленными записями (для макросов, zip slip и т. п.)."""
    source = zipfile.ZipFile(io.BytesIO(base))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for item in source.infolist():
            zf.writestr(item, source.read(item.filename))
        for name, payload in entries.items():
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.flag_bits |= flag_bits
            zf.writestr(info, payload)
    return buffer.getvalue()


def mark_encrypted(base: bytes, name: str) -> bytes:
    """Ставит у записи флаг «зашифровано» (бит 0) в локальном заголовке и центральном каталоге.

    zipfile сбрасывает этот флаг при записи, поэтому правим байты готового архива.
    """
    data = bytearray(base)
    info = zipfile.ZipFile(io.BytesIO(base)).getinfo(name)
    data[info.header_offset + 6] |= 0x1
    encoded = name.encode()
    position = data.find(b"PK\x01\x02")
    while position != -1:
        name_length = int.from_bytes(data[position + 28 : position + 30], "little")
        if bytes(data[position + 46 : position + 46 + name_length]) == encoded:
            data[position + 8] |= 0x1
            return bytes(data)
        position = data.find(b"PK\x01\x02", position + 4)
    raise ValueError(name)


def replace_entry(base: bytes, name: str, payload: str) -> bytes:
    source = zipfile.ZipFile(io.BytesIO(base))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for item in source.infolist():
            data = payload.encode() if item.filename == name else source.read(item.filename)
            zf.writestr(item, data)
    return buffer.getvalue()


def macro_pptx() -> bytes:
    """pptx с проектом VBA и макро-типом основной части (по сути .pptm под чужим именем)."""
    base = with_extra_entries(pptx_bytes(), {"ppt/vbaProject.bin": b"\xd0\xcf\x11\xe0VBA"})
    content_types = zipfile.ZipFile(io.BytesIO(base)).read("[Content_Types].xml").decode()
    content_types = content_types.replace(
        "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml",
        "application/vnd.ms-powerpoint.presentation.macroEnabled.main+xml",
    )
    return replace_entry(base, "[Content_Types].xml", content_types)


def zip_bomb_docx(uncompressed_mb: int = 400) -> bytes:
    """docx с записью из нулей: в сжатом виде ~0.4 МБ, в распакованном — сотни мегабайт."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", CONTENT_TYPES_DOCX)
        zf.writestr("_rels/.rels", RELS)
        zf.writestr("word/document.xml", DOCUMENT_XML.format(text="bomb"))
        chunk = b"\0" * (1024 * 1024)
        with zf.open("word/media/zeros.bin", "w") as entry:
            for _ in range(uncompressed_mb):
                entry.write(chunk)
    return buffer.getvalue()


def lying_header_zip() -> bytes:
    """Запись, у которой в заголовке указан маленький размер, а данных больше (обход проверок)."""
    data = bytearray(docx_bytes())
    payload = b"A" * 300_000
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("[Content_Types].xml", CONTENT_TYPES_DOCX)
        zf.writestr("_rels/.rels", RELS)
        zf.writestr("word/document.xml", DOCUMENT_XML.format(text="x"))
        zf.writestr("word/media/big.bin", payload)
    data = bytearray(buffer.getvalue())
    # Подменяем размер в центральном каталоге: 300000 → 10 (CRC не совпадёт при чтении).
    size_bytes = len(payload).to_bytes(4, "little")
    index = data.rfind(size_bytes)
    data[index : index + 4] = (10).to_bytes(4, "little")
    return bytes(data)


XXE_DOCUMENT = (
    '<?xml version="1.0"?><!DOCTYPE w [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    "<w:body><w:p><w:r><w:t>&xxe;</w:t></w:r></w:p></w:body></w:document>"
)
BILLION_LAUGHS = (
    '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
    '<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
    '<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">]>'
    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    "<w:body><w:p><w:r><w:t>&lol3;</w:t></w:r></w:p></w:body></w:document>"
)


def eicar_pdf() -> bytes:
    return pdf_bytes(eicar_bytes())
