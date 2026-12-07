"""Security Gate (раздел 5.1): проверки загрузок до сохранения и до роутера.

Порядок: 1) лимиты; 2) белый список расширений (.pptm и другие макро-форматы — отказ);
3) magic bytes; 4) zip: бомба, zip slip, шифрование, макросы, обязательные части;
5) все XML-части через defusedxml. Шаги 4–5 только для docx и pptx.
Шаги 6 (карантин в SeaweedFS) и 7 (антивирус в mcp, права — у backend) выполняет JobService.

Отказ по любому файлу отклоняет весь запрос; причины по всем файлам собираются вместе.
"""

import hashlib
import io
import re
import unicodedata
import zipfile
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import PurePosixPath
from xml.etree.ElementTree import ParseError

from defusedxml import DefusedXmlException
from defusedxml import ElementTree as SafeET


class FileKind(StrEnum):
    PPTX = "pptx"
    DOCX = "docx"
    PDF = "pdf"
    PNG = "png"
    JPG = "jpg"
    HTML = "html"


EXTENSIONS: dict[str, FileKind] = {
    ".pptx": FileKind.PPTX,
    ".docx": FileKind.DOCX,
    ".pdf": FileKind.PDF,
    ".png": FileKind.PNG,
    ".jpg": FileKind.JPG,
    ".jpeg": FileKind.JPG,
    ".html": FileKind.HTML,
    ".htm": FileKind.HTML,
}
MACRO_EXTENSIONS = {".pptm", ".potm", ".ppsm", ".docm", ".dotm", ".xlsm", ".xltm", ".ppam"}
MEDIA_TYPES: dict[FileKind, str] = {
    FileKind.PPTX: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    FileKind.DOCX: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    FileKind.PDF: "application/pdf",
    FileKind.PNG: "image/png",
    FileKind.JPG: "image/jpeg",
    FileKind.HTML: "text/html",
}
MAIN_PART: dict[FileKind, str] = {
    FileKind.PPTX: "ppt/presentation.xml",
    FileKind.DOCX: "word/document.xml",
}
MACRO_CONTENT_TYPES = (
    "macroenabled",
    "application/vnd.ms-office.vbaproject",
    "application/vnd.ms-office.activex",
)
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
ZIP_MAGIC = b"PK\x03\x04"
XML_SUFFIXES = (".xml", ".rels", ".vml")
_DRIVE = re.compile(r"^[A-Za-z]:")
_HTML_MARK = re.compile(rb"<!doctype\s+html|<html[\s>]", re.IGNORECASE)

MESSAGES = {
    "too_many_files": "Слишком много файлов",
    "file_too_large": "Файл больше допустимого размера",
    "empty_file": "Пустой файл",
    "extension_not_allowed": "Такой тип файла не принимается",
    "macro_enabled": "Файлы с макросами не принимаются",
    "content_mismatch": "Содержимое файла не соответствует расширению или файл повреждён",
    "encrypted_or_legacy_office": "Файл защищён паролем или в старом формате Office",
    "zip_bomb": "Архив документа подозрительно сильно сжат или слишком велик",
    "zip_slip": "В архиве документа недопустимые пути",
    "zip_encrypted": "В архиве документа зашифрованные части",
    "xml_unsafe": "В документе небезопасный XML (DTD или сущности)",
    "xml_invalid": "В документе повреждённый XML",
}


@dataclass(frozen=True)
class GateLimits:
    max_files: int = 10
    max_file_bytes: int = 20 * 1024 * 1024
    max_zip_entries: int = 5_000
    max_zip_total_bytes: int = 300 * 1024 * 1024
    max_zip_entry_bytes: int = 150 * 1024 * 1024
    max_zip_ratio: float = 200.0
    ratio_check_min_bytes: int = 1024 * 1024
    max_xml_entry_bytes: int = 30 * 1024 * 1024


@dataclass(frozen=True)
class IncomingFile:
    filename: str
    data: bytes


@dataclass(frozen=True)
class CheckedFile:
    filename: str
    kind: FileKind
    extension: str
    media_type: str
    data: bytes = field(repr=False)
    sha256: str
    size: int


@dataclass(frozen=True)
class Rejection:
    filename: str | None
    code: str
    message: str


class GateError(Exception):
    def __init__(self, rejections: list[Rejection]) -> None:
        super().__init__("; ".join(f"{r.filename}: {r.code}" for r in rejections))
        self.rejections = rejections


class _Reject(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def display_name(filename: str) -> str:
    """Имя для показа пользователю: без пути, управляющих символов и с ограничением длины.

    В ключи хранилища это имя не попадает никогда (ключ строит app.core.keys).
    """
    name = unicodedata.normalize("NFC", filename or "")
    name = re.split(r"[\\/]", name)[-1]
    name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C").strip(" .")
    return name[:255] or "file"


def check_files(files: list[IncomingFile], limits: GateLimits) -> list[CheckedFile]:
    if len(files) > limits.max_files:
        raise GateError([Rejection(None, "too_many_files", MESSAGES["too_many_files"])])
    accepted: list[CheckedFile] = []
    rejections: list[Rejection] = []
    for incoming in files:
        name = display_name(incoming.filename)
        try:
            accepted.append(_check_one(name, incoming.data, limits))
        except _Reject as reject:
            rejections.append(Rejection(name, reject.code, MESSAGES[reject.code]))
    if rejections:
        raise GateError(rejections)
    return accepted


def _check_one(name: str, data: bytes, limits: GateLimits) -> CheckedFile:
    # 1. лимиты
    if not data:
        raise _Reject("empty_file")
    if len(data) > limits.max_file_bytes:
        raise _Reject("file_too_large")
    # 2. белый список расширений
    extension = PurePosixPath(name).suffix.lower()
    if extension in MACRO_EXTENSIONS:
        raise _Reject("macro_enabled")
    kind = EXTENSIONS.get(extension)
    if kind is None:
        raise _Reject("extension_not_allowed")
    # 3. magic bytes
    _check_magic(kind, data)
    # 4–5. zip и XML для OOXML
    if kind in MAIN_PART:
        _check_ooxml(kind, data, limits)
    return CheckedFile(
        filename=name,
        kind=kind,
        extension=".jpg" if kind is FileKind.JPG else extension,
        media_type=MEDIA_TYPES[kind],
        data=data,
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data),
    )


def _check_magic(kind: FileKind, data: bytes) -> None:
    if kind in MAIN_PART:
        if data.startswith(OLE_MAGIC):
            raise _Reject("encrypted_or_legacy_office")
        ok = data.startswith(ZIP_MAGIC)
    elif kind is FileKind.PDF:
        ok = b"%PDF-" in data[:1024]
    elif kind is FileKind.PNG:
        ok = data.startswith(b"\x89PNG\r\n\x1a\n")
    elif kind is FileKind.JPG:
        ok = data.startswith(b"\xff\xd8\xff")
    else:  # HTML: текст без нулевых байтов и с разметкой в начале
        head = data[:4096]
        ok = b"\x00" not in head and _HTML_MARK.search(head) is not None
        if ok:
            try:
                head.decode("utf-8-sig")
            except UnicodeDecodeError:
                ok = _decodes_partially(head)
    if not ok:
        raise _Reject("content_mismatch")


def _decodes_partially(head: bytes) -> bool:
    """Обрезанный посередине многобайтный символ на границе 4 КБ — не повод для отказа."""
    try:
        head[:-3].decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    return True


def _unsafe_name(name: str) -> bool:
    if not name or "\x00" in name or "\\" in name or name.startswith("/") or _DRIVE.match(name):
        return True
    return ".." in name.split("/")


def _check_ooxml(kind: FileKind, data: bytes, limits: GateLimits) -> None:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        entries = archive.infolist()
    except (zipfile.BadZipFile, ValueError, OSError) as error:
        raise _Reject("content_mismatch") from error

    if len(entries) > limits.max_zip_entries:
        raise _Reject("zip_bomb")
    names = {info.filename for info in entries}
    declared_total = 0
    for info in entries:
        if _unsafe_name(info.filename):
            raise _Reject("zip_slip")
        if info.flag_bits & 0x1:
            raise _Reject("zip_encrypted")
        lowered = info.filename.lower()
        if (
            lowered.endswith(("vbaproject.bin", "vbaprojectsignature.bin"))
            or "/activex/" in lowered
        ):
            raise _Reject("macro_enabled")
        declared_total += info.file_size
        if info.file_size > limits.max_zip_entry_bytes:
            raise _Reject("zip_bomb")
        if (
            info.file_size >= limits.ratio_check_min_bytes
            and info.file_size / max(info.compress_size, 1) > limits.max_zip_ratio
        ):
            raise _Reject("zip_bomb")
    if declared_total > limits.max_zip_total_bytes:
        raise _Reject("zip_bomb")
    if "[Content_Types].xml" not in names or MAIN_PART[kind] not in names:
        raise _Reject("content_mismatch")

    # Распаковываем всё потоково с ограничением: заголовкам архива верить нельзя.
    total = 0
    for info in entries:
        is_xml = info.filename.lower().endswith(XML_SUFFIXES) or info.filename.endswith(
            "[Content_Types].xml"
        )
        chunks: list[bytes] = []
        size = 0
        try:
            with archive.open(info) as stream:
                while chunk := stream.read(64 * 1024):
                    size += len(chunk)
                    total += len(chunk)
                    if size > limits.max_zip_entry_bytes or total > limits.max_zip_total_bytes:
                        raise _Reject("zip_bomb")
                    if size > info.file_size + 1024:
                        raise _Reject("zip_bomb")
                    if is_xml:
                        if size > limits.max_xml_entry_bytes:
                            raise _Reject("zip_bomb")
                        chunks.append(chunk)
        except (zipfile.BadZipFile, EOFError, OSError, ValueError) as error:
            raise _Reject("content_mismatch") from error
        if is_xml:
            _check_xml(b"".join(chunks), info.filename)


def _check_xml(payload: bytes, filename: str) -> None:
    try:
        root = SafeET.fromstring(
            payload, forbid_dtd=True, forbid_entities=True, forbid_external=True
        )
    except DefusedXmlException as error:
        raise _Reject("xml_unsafe") from error
    except ParseError as error:
        raise _Reject("xml_invalid") from error
    if filename == "[Content_Types].xml":
        for element in root.iter():
            content_type = (element.get("ContentType") or "").lower()
            if any(marker in content_type for marker in MACRO_CONTENT_TYPES):
                raise _Reject("macro_enabled")
