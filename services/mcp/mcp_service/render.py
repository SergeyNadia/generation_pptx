"""render_preview: .pptx → PDF (LibreOffice headless) → PNG по слайду (pypdfium2).

Работает во временной папке с отдельным профилем LibreOffice; таймаут убивает зависший
soffice вместе с дочерними процессами (раздел 6: парсеры и LibreOffice без лишних прав).
"""

import io
import shutil
import tempfile
from pathlib import Path

import pypdfium2 as pdfium

from mcp_service.procs import run_limited

MAX_SLIDES = 50


class RenderError(RuntimeError):
    pass


def soffice_binary() -> str:
    for name in ("soffice", "libreoffice"):
        path = shutil.which(name)
        if path:
            return path
    raise RenderError("LibreOffice не установлен")


def pptx_to_pdf(pptx: bytes, timeout_s: float, binary: str | None = None) -> bytes:
    with tempfile.TemporaryDirectory(prefix="render-") as tmp:
        work = Path(tmp)
        source = work / "deck.pptx"
        source.write_bytes(pptx)
        profile = (work / "profile").as_uri()
        run_limited(
            [
                binary or soffice_binary(),
                f"-env:UserInstallation={profile}",
                "--headless",
                "--norestore",
                "--nologo",
                "--convert-to",
                "pdf",
                "--outdir",
                str(work),
                str(source),
            ],
            timeout_s=timeout_s,
            cwd=work,
        )
        result = work / "deck.pdf"
        if not result.exists():
            raise RenderError("LibreOffice не создал PDF")
        return result.read_bytes()


def pdf_to_pngs(pdf: bytes, width_px: int = 1280) -> list[bytes]:
    document = pdfium.PdfDocument(pdf)
    try:
        if len(document) > MAX_SLIDES:
            raise RenderError(f"слишком много страниц: {len(document)}")
        images = []
        for page in document:
            scale = width_px / page.get_width()
            bitmap = page.render(scale=scale)
            buffer = io.BytesIO()
            bitmap.to_pil().save(buffer, format="PNG", optimize=True)
            images.append(buffer.getvalue())
        return images
    finally:
        document.close()


def render_pptx(pptx: bytes, timeout_s: float, width_px: int = 1280) -> list[bytes]:
    return pdf_to_pngs(pptx_to_pdf(pptx, timeout_s), width_px)
