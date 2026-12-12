"""Сверка SHA-256 скачанного со списком хешей того же релиза (формат
sha256sum: «хеш  имя»). Общая для самообновления и установки инструментов."""

from __future__ import annotations

import hashlib
import re

import httpx

from managers.infra.http import get_ok

_HEX64 = re.compile(r"[0-9a-fA-F]{64}")


class ChecksumError(RuntimeError):
    """Хеш не совпал или его нет в списке: скачанное не используется."""


def parse_checksums(text: str) -> dict[str, str]:
    """Строки «хеш  имя» / «хеш *имя» → {имя: хеш в нижнем регистре}."""
    sums: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.strip().split(maxsplit=1)
        if len(parts) == 2 and _HEX64.fullmatch(parts[0]):
            sums[parts[1].lstrip("*").strip()] = parts[0].lower()
    return sums


async def expected_sha256(client: httpx.AsyncClient, sums_url: str, name: str) -> str:
    """Хеш файла name из списка по ссылке. Список недоступен — исключение
    сети; имени в нём нет — ChecksumError."""
    digest = parse_checksums((await get_ok(client, sums_url)).text).get(name)
    if not digest:
        raise ChecksumError(f"{name}: no checksum in {sums_url}")
    return digest


def verify_sha256(path: str, expected: str) -> None:
    """Сверить файл с ожидаемым хешем; не совпал — ChecksumError."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    if h.hexdigest() != expected.lower():
        raise ChecksumError(f"{path}: checksum mismatch")
