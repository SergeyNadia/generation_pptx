"""find_image: банк картинок (Unsplash или Pexels) с защитой от SSRF (раздел 6).

- запросы только на разрешённые хосты (IMAGE_BANK_ALLOWED_HOSTS), только https;
- адреса хоста резолвятся и проверяются: частные, loopback, link-local и т. п. — отказ;
- редиректы не выполняются автоматически: каждый Location проходит ту же проверку (≤ 3);
- тело читается потоком с лимитом размера; MIME только image/jpeg, image/png, image/webp;
- картинка открывается Pillow: формат совпадает с MIME, пикселей не больше лимита.
[Допущение] Между проверкой адреса и соединением DNS может смениться (rebinding); риск
снижен списком разрешённых хостов банка картинок.
"""

import hashlib
import io
import ipaddress
import socket
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from PIL import Image

ALLOWED_TYPES = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}
EXTENSIONS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}
API_URLS = {"unsplash": "https://api.unsplash.com", "pexels": "https://api.pexels.com"}
MAX_REDIRECTS = 3

Resolver = Callable[[str], list[str]]


class ImageBankError(RuntimeError):
    pass


def resolve_host(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    return sorted({str(info[4][0]) for info in infos})


PER_PAGE = 10  # запас кандидатов: часть отсеивают проверки и исключения


@dataclass
class ImageBankConfig:
    provider: str
    api_key: str
    allowed_hosts: set[str]
    api_url: str = ""
    max_bytes: int = 5 * 1024 * 1024
    max_pixels: int = 40_000_000
    timeout_s: float = 15.0
    allow_private: bool = False  # только для тестов с локальным фейковым банком
    allowed_schemes: set[str] = field(default_factory=lambda: {"https"})


@dataclass
class FoundImage:
    data: bytes
    media_type: str
    extension: str
    width: int
    height: int
    author: str
    source_url: str


class ImageBank:
    def __init__(
        self,
        config: ImageBankConfig,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver = resolve_host,
    ) -> None:
        self.config = config
        self.resolver = resolver
        self.client = httpx.AsyncClient(
            transport=transport, timeout=config.timeout_s, follow_redirects=False
        )

    async def aclose(self) -> None:
        await self.client.aclose()

    # ── проверка адресов
    def guard(self, url: str) -> None:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme not in self.config.allowed_schemes:
            raise ImageBankError(f"схема {parts.scheme!r} запрещена")
        if not host or not any(
            host == allowed or host.endswith("." + allowed) for allowed in self.config.allowed_hosts
        ):
            raise ImageBankError(f"хост {host!r} не в списке разрешённых")
        if self.config.allow_private:
            return
        try:
            addresses = self.resolver(host)
        except OSError as error:
            raise ImageBankError(f"не удалось разрешить {host}") from error
        for address in addresses:
            ip = ipaddress.ip_address(address)
            if not ip.is_global or ip.is_multicast:
                raise ImageBankError(f"адрес {address} внутренний")

    async def _get(self, url: str, headers: dict[str, str] | None = None) -> httpx.Response:
        for _ in range(MAX_REDIRECTS + 1):
            self.guard(url)
            response = await self.client.send(
                self.client.build_request("GET", url, headers=headers), stream=True
            )
            if response.is_redirect:
                location = response.headers.get("location", "")
                await response.aclose()
                url = urljoin(url, location)
                continue
            return response
        raise ImageBankError("слишком много редиректов")

    # ── поиск
    async def search(self, query: str) -> list[dict[str, str]]:
        provider = self.config.provider
        base = (self.config.api_url or API_URLS.get(provider, "")).rstrip("/")
        params = f"per_page={PER_PAGE}&orientation=landscape&query={_q(query)}"
        if provider == "unsplash":
            url = f"{base}/search/photos?{params}"
            headers = {"Authorization": f"Client-ID {self.config.api_key}"}
        elif provider == "pexels":
            url = f"{base}/v1/search?{params}"
            headers = {"Authorization": self.config.api_key}
        else:
            raise ImageBankError(f"неизвестный банк картинок {provider!r}")
        response = await self._get(url, headers)
        try:
            if response.status_code != 200:
                raise ImageBankError(f"банк картинок ответил {response.status_code}")
            data = await _read_limited(response, 2 * 1024 * 1024)
        finally:
            await response.aclose()
        return _candidates(provider, httpx.Response(200, content=data).json())

    # ── скачивание и проверка
    async def download(self, url: str) -> tuple[bytes, str]:
        response = await self._get(url)
        try:
            if response.status_code != 200:
                raise ImageBankError(f"картинка недоступна: {response.status_code}")
            media_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
            if media_type not in ALLOWED_TYPES:
                raise ImageBankError(f"недопустимый тип {media_type!r}")
            declared = int(response.headers.get("content-length", "0") or 0)
            if declared > self.config.max_bytes:
                raise ImageBankError("картинка слишком большая")
            data = await _read_limited(response, self.config.max_bytes)
        finally:
            await response.aclose()
        return data, media_type

    def validate(self, data: bytes, media_type: str) -> tuple[int, int, str]:
        try:
            with Image.open(io.BytesIO(data)) as image:
                width, height = image.size
                image_format = image.format or ""
                if width * height > self.config.max_pixels:
                    raise ImageBankError("слишком много пикселей")
                image.verify()
        except ImageBankError:
            raise
        except Exception as error:
            raise ImageBankError("файл не открывается как картинка") from error
        if image_format != ALLOWED_TYPES[media_type]:
            raise ImageBankError(f"содержимое {image_format} не совпадает с {media_type}")
        return width, height, image_format

    async def find(self, query: str, skip: frozenset[str] = frozenset()) -> FoundImage:
        """Первый годный кандидат; skip — дайджесты (sha256[:32]) картинок других слайдов."""
        problems: list[str] = []
        for candidate in await self.search(query):
            try:
                data, media_type = await self.download(candidate["url"])
                width, height, image_format = self.validate(data, media_type)
            except ImageBankError as error:
                problems.append(str(error))
                continue
            if hashlib.sha256(data).hexdigest()[:32] in skip:
                problems.append("уже есть на другом слайде")
                continue
            return FoundImage(
                data,
                media_type,
                EXTENSIONS[image_format],
                width,
                height,
                candidate.get("author", ""),
                candidate.get("page", ""),
            )
        raise ImageBankError("подходящая картинка не найдена: " + "; ".join(problems[:3]))


async def _read_limited(response: httpx.Response, limit: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > limit:
            raise ImageBankError("ответ больше допустимого размера")
        chunks.append(chunk)
    return b"".join(chunks)


def _q(query: str) -> str:
    from urllib.parse import quote

    return quote(query.strip()[:100])


def _candidates(provider: str, data: Any) -> list[dict[str, str]]:
    result = []
    if provider == "unsplash":
        for item in data.get("results", []):
            result.append(
                {
                    "url": str(item.get("urls", {}).get("regular", "")),
                    "author": str(item.get("user", {}).get("name", "")),
                    "page": str(item.get("links", {}).get("html", "")),
                }
            )
    else:
        for item in data.get("photos", []):
            result.append(
                {
                    "url": str(item.get("src", {}).get("large", "")),
                    "author": str(item.get("photographer", "")),
                    "page": str(item.get("url", "")),
                }
            )
    return [c for c in result if c["url"]]
