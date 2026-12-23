"""Антивирус для инструмента scan_file.

ClamdScanner — ClamAV через протокол clamd (INSTREAM) по unix-сокету или TCP; демон clamd
работает в том же контейнере mcp, базы обновляются при сборке образа (раздел 5.1, шаг 7).
SignatureScanner — запасной режим ANTIVIRUS_MODE=signature (только EICAR), для разработки,
когда базы ClamAV недоступны. По умолчанию — clamav, при недоступности демона — отказ.
"""

import base64
import socket
import struct
from typing import Any, Protocol

# EICAR в base64: антивирус на машине разработчика не тронет исходник.
_EICAR = base64.b64decode(
    "WDVPIVAlQEFQWzRcUFpYNTQoUF4pN0NDKTd9JEVJQ0FSLVNUQU5EQVJELUFOVElWSVJVUy1URVNULUZJTEUhJEgrSCo="
)
CHUNK = 64 * 1024


class ScannerError(RuntimeError):
    """Антивирус недоступен или ответил ошибкой: файл считается непроверенным (fail closed)."""


class Scanner(Protocol):
    engine: str

    def scan(self, data: bytes) -> dict[str, Any]: ...


class SignatureScanner:
    engine = "signature"

    def scan(self, data: bytes) -> dict[str, Any]:
        if _EICAR in data:
            return {
                "verdict": "infected",
                "signature": "Eicar-Test-Signature",
                "engine": self.engine,
            }
        return {"verdict": "clean", "signature": None, "engine": self.engine}


class ClamdScanner:
    engine = "clamav"

    def __init__(self, address: str, timeout_s: float = 60.0) -> None:
        """address: путь к unix-сокету (/tmp/clamd.sock) или host:port."""
        self.address = address
        self.timeout_s = timeout_s

    def _connect(self) -> socket.socket:
        if ":" in self.address and not self.address.startswith("/"):
            host, port = self.address.rsplit(":", 1)
            return socket.create_connection((host, int(port)), timeout=self.timeout_s)
        family = getattr(socket, "AF_UNIX", None)
        if family is None:  # Windows: unix-сокетов нет — clamd недоступен (fail closed)
            raise OSError("unix-сокеты недоступны на этой платформе")
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.settimeout(self.timeout_s)
        sock.connect(self.address)
        return sock

    def ping(self) -> bool:
        try:
            with self._connect() as sock:
                sock.sendall(b"zPING\0")
                return sock.recv(64).rstrip(b"\0") == b"PONG"
        except OSError:
            return False

    def scan(self, data: bytes) -> dict[str, Any]:
        try:
            with self._connect() as sock:
                sock.sendall(b"zINSTREAM\0")
                for start in range(0, len(data), CHUNK):
                    chunk = data[start : start + CHUNK]
                    sock.sendall(struct.pack(">I", len(chunk)) + chunk)
                sock.sendall(struct.pack(">I", 0))
                reply = b""
                while not reply.endswith(b"\0"):
                    part = sock.recv(4096)
                    if not part:
                        break
                    reply += part
        except OSError as error:
            raise ScannerError(f"clamd недоступен: {type(error).__name__}") from error
        text = reply.rstrip(b"\0").decode(errors="replace")
        # Ответ: "stream: OK", "stream: <Signature> FOUND" или "... ERROR".
        if text.endswith(" OK"):
            return {"verdict": "clean", "signature": None, "engine": self.engine}
        if text.endswith(" FOUND"):
            signature = text.removeprefix("stream: ").removesuffix(" FOUND")
            return {"verdict": "infected", "signature": signature, "engine": self.engine}
        raise ScannerError(f"clamd: {text[:200]}")
