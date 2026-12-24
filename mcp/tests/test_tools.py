"""Этап 4: инструменты mcp — антивирус, рендер, банк картинок (SSRF), таймауты процессов."""

import hashlib
import io
import os
import shutil
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp_harness import call
from mcp_service.antivirus import ClamdScanner, ScannerError, SignatureScanner
from mcp_service.images import ImageBank, ImageBankConfig, ImageBankError
from mcp_service.procs import ProcessTimeoutError, run_limited
from mcp_service.server import ServiceState
from mcp_service.storage import MemoryStorage
from PIL import Image, ImageChops

FIXTURES = Path(__file__).parent / "fixtures"
EICAR = bytes.fromhex(
    "58354f2150254041505b345c505a58353428505e2937434329377d2445494341522d5354414e444152442d"
    "414e544956495255532d544553542d46494c452124482b482a"
)
CLAMD_SOCKET = os.environ.get("TEST_CLAMD_SOCKET", "/tmp/clamtest/clamd.sock")
needs_clamd = pytest.mark.skipif(not Path(CLAMD_SOCKET).exists(), reason="нет clamd")
needs_soffice = pytest.mark.skipif(shutil.which("soffice") is None, reason="нет LibreOffice")
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="только Linux: sh, killpg, AF_UNIX")


# ---------------------------------------------------------------- антивирус


@needs_clamd
@pytest.mark.integration
def test_clamd_detects_eicar_and_passes_clean() -> None:
    scanner = ClamdScanner(CLAMD_SOCKET)
    assert scanner.ping()
    assert scanner.scan(b"%PDF-1.7 clean")["verdict"] == "clean"
    infected = scanner.scan(b"%PDF-1.7 " + EICAR + b" tail")
    assert infected["verdict"] == "infected"
    assert infected["engine"] == "clamav"
    big = b"x" * (3 * 1024 * 1024) + EICAR  # сигнатура после нескольких блоков INSTREAM
    assert scanner.scan(big)["verdict"] == "infected"


@posix_only
def test_clamd_unavailable_fails_closed(tmp_path: Path) -> None:
    scanner = ClamdScanner(str(tmp_path / "missing.sock"), timeout_s=1)
    assert not scanner.ping()
    with pytest.raises(ScannerError):
        scanner.scan(b"data")


@posix_only
async def test_scan_tool_errors_are_reported_not_crashing(tmp_path: Path) -> None:
    storage = MemoryStorage()
    storage.objects["uploads/u/j/a.pdf"] = b"%PDF"
    state = ServiceState(storage=storage, scanner=ClamdScanner(str(tmp_path / "x.sock"), 1))
    result = await call(state, "scan_file", {"key": "uploads/u/j/a.pdf"})
    assert result.is_error
    assert "ScannerError" in result.content[0].text


async def test_scan_tool_signature_mode() -> None:
    storage = MemoryStorage()
    storage.objects["uploads/u/j/v.pdf"] = b"%PDF " + EICAR
    state = ServiceState(storage=storage, scanner=SignatureScanner())
    result = await call(state, "scan_file", {"key": "uploads/u/j/v.pdf"})
    assert result.structured_content["verdict"] == "infected"


# ---------------------------------------------------------------- таймауты процессов


@posix_only
def test_timeout_kills_whole_process_group(tmp_path: Path) -> None:
    marker = tmp_path / "child.pid"
    script = f"sleep 60 & echo $! > {marker}; wait"
    started = time.monotonic()
    with pytest.raises(ProcessTimeoutError):
        run_limited(["sh", "-c", script], timeout_s=0.5, cwd=tmp_path)
    assert time.monotonic() - started < 5
    child = int(marker.read_text())
    time.sleep(0.2)
    assert not process_running(child), "дочерний процесс пережил таймаут"


def process_running(pid: int) -> bool:
    """Жив ли процесс. Зомби (убит, но не прибран родителем) считается завершённым."""
    try:
        status = Path(f"/proc/{pid}/status").read_text()
    except FileNotFoundError:
        return False
    state = next((line for line in status.splitlines() if line.startswith("State:")), "")
    return "Z" not in state.split()[1:2]


@posix_only
def test_subprocess_env_has_no_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QDRANT_API_KEY", "super-secret")
    result = run_limited(["sh", "-c", "env"], timeout_s=5, cwd=tmp_path)
    assert b"super-secret" not in result.stdout
    assert f"HOME={tmp_path}".encode() in result.stdout


# ---------------------------------------------------------------- рендер


@needs_soffice
async def test_render_preview_matches_golden() -> None:
    storage = MemoryStorage()
    key = "versions/owner1/pres1/ver1.pptx"
    storage.objects[key] = (FIXTURES / "three_slides.pptx").read_bytes()
    state = ServiceState(storage=storage)
    result = await call(state, "render_preview", {"key": key, "width_px": 640})
    assert not result.is_error, result.content
    data = result.structured_content
    assert data["keys"] == [f"previews/owner1/ver1/{n:03d}.png" for n in (1, 2, 3)]
    actual = Image.open(io.BytesIO(storage.objects[data["keys"][0]])).convert("RGB")
    golden = Image.open(FIXTURES / "golden_slide1_640.png").convert("RGB")
    assert actual.size == golden.size
    histogram = ImageChops.difference(actual, golden).convert("L").histogram()
    changed = sum(histogram[16:]) / (actual.size[0] * actual.size[1])
    assert changed < 0.02, f"отличается {changed:.1%} пикселей"


async def test_render_preview_rejects_foreign_keys() -> None:
    state = ServiceState(storage=MemoryStorage())
    for key in ("uploads/u/j/x.pptx", "versions/../../etc/passwd", "previews/u/v/001.png"):
        result = await call(state, "render_preview", {"key": key})
        assert result.is_error


# ---------------------------------------------------------------- банк картинок и SSRF


def png(width: int = 64, height: int = 48) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (10, 120, 200)).save(buffer, "PNG")
    return buffer.getvalue()


def jpeg() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), (200, 10, 10)).save(buffer, "JPEG")
    return buffer.getvalue()


def bank(
    routes: dict[str, Callable[[httpx.Request], httpx.Response]],
    resolver: Callable[[str], list[str]] = lambda host: ["93.184.216.34"],
    **config: Any,
) -> ImageBank:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        for prefix, route in routes.items():
            if url.startswith(prefix):
                return route(request)
        return httpx.Response(404)

    options: dict[str, Any] = {
        "provider": "unsplash",
        "api_key": "k",
        "allowed_hosts": {"api.unsplash.com", "images.unsplash.com"},
        **config,
    }
    return ImageBank(ImageBankConfig(**options), httpx.MockTransport(handler), resolver)


def search_result(*urls: str) -> Callable[[httpx.Request], httpx.Response]:
    results = [
        {
            "urls": {"regular": u},
            "user": {"name": "Автор"},
            "links": {"html": "https://unsplash.com/p"},
        }
        for u in urls
    ]
    return lambda request: httpx.Response(200, json={"results": results})


def image(
    data: bytes, media: str = "image/png", **headers: str
) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(
        200, content=data, headers={"content-type": media, **headers}
    )


async def test_find_image_happy_path_and_storage() -> None:
    images = bank(
        {
            "https://api.unsplash.com/search/photos": search_result(
                "https://images.unsplash.com/a"
            ),
            "https://images.unsplash.com/a": image(png()),
        }
    )
    storage = MemoryStorage()
    result = await call(
        ServiceState(storage=storage, images=images),
        "find_image",
        {"query": "кофе"},
        owner="u1",
    )
    data = result.structured_content
    assert data["key"].startswith("images/u1/")
    assert data["key"].endswith(".png")
    assert (data["width"], data["height"], data["author"]) == (64, 48, "Автор")
    assert storage.objects[data["key"]] == png()


@pytest.mark.parametrize(
    ("address", "reason"),
    [
        ("10.0.0.5", "частная сеть"),
        ("127.0.0.1", "loopback"),
        ("169.254.169.254", "метаданные облака"),
        ("::1", "loopback v6"),
        ("100.64.0.1", "CGNAT"),
    ],
)
async def test_internal_addresses_blocked(address: str, reason: str) -> None:
    images = bank({}, resolver=lambda host: [address])
    with pytest.raises(ImageBankError, match="внутренний"):
        await images.download("https://images.unsplash.com/evil")


async def test_host_not_in_allowlist_and_http_scheme() -> None:
    images = bank({})
    with pytest.raises(ImageBankError, match="не в списке"):
        await images.download("https://evil.example.com/x.png")
    with pytest.raises(ImageBankError, match="схема"):
        await images.download("http://images.unsplash.com/x.png")
    with pytest.raises(ImageBankError, match="не в списке"):
        await images.download("https://images.unsplash.com.evil.example/x.png")


async def test_redirects_are_checked() -> None:
    to_internal = bank(
        {
            "https://images.unsplash.com/r": lambda r: httpx.Response(
                302, headers={"location": "https://evil.example/x"}
            )
        }
    )
    with pytest.raises(ImageBankError, match="не в списке"):
        await to_internal.download("https://images.unsplash.com/r")
    loop = bank(
        {
            "https://images.unsplash.com/loop": lambda r: httpx.Response(
                302, headers={"location": "/loop"}
            )
        }
    )
    with pytest.raises(ImageBankError, match="редирект"):
        await loop.download("https://images.unsplash.com/loop")


async def test_mime_size_and_content_checks() -> None:
    images = bank(
        {
            "https://images.unsplash.com/html": image(b"<html>", "text/html"),
            "https://images.unsplash.com/big": image(
                b"x" * 100, "image/png", **{"content-length": str(10**9)}
            ),
            "https://images.unsplash.com/stream": image(png(), "image/png"),
        },
        max_bytes=50,
    )
    with pytest.raises(ImageBankError, match="тип"):
        await images.download("https://images.unsplash.com/html")
    with pytest.raises(ImageBankError, match="большая"):
        await images.download("https://images.unsplash.com/big")
    with pytest.raises(ImageBankError, match=r"большая|размер"):
        await images.download("https://images.unsplash.com/stream")


def test_image_validation() -> None:
    images = bank({}, max_pixels=10_000)
    assert images.validate(png(64, 48), "image/png")[:2] == (64, 48)
    with pytest.raises(ImageBankError, match="не совпадает"):
        images.validate(jpeg(), "image/png")
    with pytest.raises(ImageBankError, match="пикселей"):
        images.validate(png(200, 200), "image/png")  # «бомба» по числу пикселей
    with pytest.raises(ImageBankError, match="не открывается"):
        images.validate(b"\x89PNG\r\n\x1a\n garbage", "image/png")


async def test_find_skips_bad_candidates() -> None:
    images = bank(
        {
            "https://api.unsplash.com/search/photos": search_result(
                "https://evil.example/1",
                "https://images.unsplash.com/html",
                "https://images.unsplash.com/ok",
            ),
            "https://images.unsplash.com/html": image(b"<html>", "text/html"),
            "https://images.unsplash.com/ok": image(jpeg(), "image/jpeg"),
        }
    )
    found = await images.find("кофе")
    assert (found.media_type, found.extension) == ("image/jpeg", ".jpg")


async def test_find_skips_images_used_on_other_slides() -> None:
    first, second = png(), jpeg()
    images = bank(
        {
            "https://api.unsplash.com/search/photos": search_result(
                "https://images.unsplash.com/first", "https://images.unsplash.com/second"
            ),
            "https://images.unsplash.com/first": image(first, "image/png"),
            "https://images.unsplash.com/second": image(second, "image/jpeg"),
        }
    )
    assert (await images.find("city skyline")).data == first
    used = frozenset({hashlib.sha256(first).hexdigest()[:32]})
    assert (await images.find("city skyline", used)).data == second
