"""Этап 2: Security Gate (раздел 5.1) на каталоге атакующих файлов (раздел 9.3)."""

import pytest
from app.security.gate import GateError, GateLimits, IncomingFile, check_files
from attack_files import (
    BILLION_LAUGHS,
    HTML_BYTES,
    JPG_BYTES,
    PNG_BYTES,
    XXE_DOCUMENT,
    docx_bytes,
    lying_header_zip,
    macro_pptx,
    mark_encrypted,
    pdf_bytes,
    pptx_bytes,
    with_extra_entries,
    zip_bomb_docx,
)

LIMITS = GateLimits(max_files=10, max_file_bytes=20 * 1024 * 1024)


def rejected_codes(files: list[IncomingFile], limits: GateLimits = LIMITS) -> list[str]:
    with pytest.raises(GateError) as error:
        check_files(files, limits)
    return [r.code for r in error.value.rejections]


@pytest.mark.parametrize(
    ("name", "data", "kind"),
    [
        ("deck.pptx", pptx_bytes(), "pptx"),
        ("Отчёт за 2026.docx", docx_bytes(), "docx"),
        ("report.pdf", pdf_bytes(), "pdf"),
        ("scan.PNG", PNG_BYTES, "png"),
        ("photo.jpeg", JPG_BYTES, "jpg"),
        ("photo.jpg", JPG_BYTES, "jpg"),
        ("page.html", HTML_BYTES, "html"),
    ],
)
def test_good_files_pass(name: str, data: bytes, kind: str) -> None:
    [checked] = check_files([IncomingFile(name, data)], LIMITS)
    assert checked.kind == kind
    assert checked.size == len(data)
    assert len(checked.sha256) == 64


def test_display_name_is_sanitized() -> None:
    [checked] = check_files([IncomingFile("..\\..\\C:/tmp/\x00evil\n.pdf", pdf_bytes())], LIMITS)
    assert checked.filename == "evil.pdf"


# ---------------------------------------------------------------- лимиты


def test_too_many_files() -> None:
    files = [IncomingFile(f"{n}.pdf", pdf_bytes(str(n).encode())) for n in range(11)]
    assert rejected_codes(files) == ["too_many_files"]


def test_exactly_max_files_pass() -> None:
    files = [IncomingFile(f"{n}.pdf", pdf_bytes(str(n).encode())) for n in range(10)]
    assert len(check_files(files, LIMITS)) == 10


def test_file_too_large_and_boundary() -> None:
    limits = GateLimits(max_files=10, max_file_bytes=1000)
    exact = pdf_bytes(b"x" * (1000 - len(pdf_bytes(b""))))
    assert len(exact) == 1000
    assert len(check_files([IncomingFile("ok.pdf", exact)], limits)) == 1
    assert rejected_codes([IncomingFile("big.pdf", exact + b" ")], limits) == ["file_too_large"]


def test_empty_file() -> None:
    assert rejected_codes([IncomingFile("empty.pdf", b"")]) == ["empty_file"]


# ---------------------------------------------------------------- расширения и содержимое


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("deck.pptm", "macro_enabled"),
        ("doc.docm", "macro_enabled"),
        ("run.exe", "extension_not_allowed"),
        ("report.pdf.exe", "extension_not_allowed"),
        ("noext", "extension_not_allowed"),
        ("table.xlsx", "extension_not_allowed"),
        ("old.ppt", "extension_not_allowed"),
    ],
)
def test_extension_whitelist(name: str, code: str) -> None:
    assert rejected_codes([IncomingFile(name, pptx_bytes())]) == [code]


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("image.png", pdf_bytes()),  # pdf под видом png
        ("report.pdf", PNG_BYTES),  # png под видом pdf
        ("deck.pptx", docx_bytes()),  # docx под видом pptx
        ("doc.docx", pptx_bytes()),  # pptx под видом docx
        ("doc.docx", b"PK\x03\x04 not really a zip"),
        ("photo.jpg", b"GIF89a....."),
        ("page.html", b"\x00\x01binary\x00junk"),
        ("page.html", b"just text, no markup"),
    ],
)
def test_content_must_match_extension(name: str, data: bytes) -> None:
    assert rejected_codes([IncomingFile(name, data)]) == ["content_mismatch"]


def test_password_protected_office_file() -> None:
    ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 512
    assert rejected_codes([IncomingFile("secret.docx", ole)]) == ["encrypted_or_legacy_office"]


# ---------------------------------------------------------------- zip


def test_macro_inside_pptx() -> None:
    assert rejected_codes([IncomingFile("deck.pptx", macro_pptx())]) == ["macro_enabled"]


def test_zip_bomb() -> None:
    assert rejected_codes([IncomingFile("bomb.docx", zip_bomb_docx())]) == ["zip_bomb"]


def test_zip_with_lying_header_is_rejected() -> None:
    codes = rejected_codes([IncomingFile("lie.docx", lying_header_zip())])
    assert codes[0] in ("zip_bomb", "content_mismatch")


def test_too_many_zip_entries() -> None:
    entries: dict[str, bytes | str] = {f"word/media/{n}.txt": b"x" for n in range(60)}
    data = with_extra_entries(docx_bytes(), entries)
    limits = GateLimits(max_files=10, max_file_bytes=10**7, max_zip_entries=50)
    assert rejected_codes([IncomingFile("many.docx", data)], limits) == ["zip_bomb"]


@pytest.mark.parametrize(
    "entry",
    ["../../evil.sh", "/etc/cron.d/evil", "word/../../evil", "C:/evil.bat", "word\\..\\evil"],
)
def test_zip_slip(entry: str) -> None:
    data = with_extra_entries(docx_bytes(), {entry: b"pwned"})
    assert rejected_codes([IncomingFile("slip.docx", data)]) == ["zip_slip"]


def test_encrypted_zip_entry() -> None:
    data = mark_encrypted(
        with_extra_entries(docx_bytes(), {"word/media/secret.bin": b"x"}), "word/media/secret.bin"
    )
    assert rejected_codes([IncomingFile("enc.docx", data)]) == ["zip_encrypted"]


# ---------------------------------------------------------------- XML


@pytest.mark.parametrize("document_xml", [XXE_DOCUMENT, BILLION_LAUGHS])
def test_unsafe_xml(document_xml: str) -> None:
    data = docx_bytes(document_xml=document_xml)
    assert rejected_codes([IncomingFile("xxe.docx", data)]) == ["xml_unsafe"]


def test_broken_xml() -> None:
    data = docx_bytes(document_xml="<w:document><unclosed>")
    assert rejected_codes([IncomingFile("broken.docx", data)]) == ["xml_invalid"]


# ---------------------------------------------------------------- несколько файлов


def test_all_problems_reported_together() -> None:
    files = [
        IncomingFile("ok.pdf", pdf_bytes()),
        IncomingFile("bad.exe", b"MZ"),
        IncomingFile("macro.pptm", pptx_bytes()),
    ]
    with pytest.raises(GateError) as error:
        check_files(files, LIMITS)
    assert [(r.filename, r.code) for r in error.value.rejections] == [
        ("bad.exe", "extension_not_allowed"),
        ("macro.pptm", "macro_enabled"),
    ]
    assert all(r.message for r in error.value.rejections)
