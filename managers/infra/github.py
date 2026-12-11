"""Релизы GitHub: один разбор ответа releases/latest для всех потребителей."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from config import safe_str
from managers.infra.http import get_ok

GITHUB_HEADERS = {"User-Agent": "SaveMedia", "Accept": "application/vnd.github+json"}


@dataclass(frozen=True)
class Release:
    tag:      str                                   # как в GitHub: v1.2.0, release-1.37.0
    page_url: str = ""
    assets:   dict[str, str] = field(default_factory=dict)   # имя → ссылка на скачивание

    def asset_url(self, name: str) -> str:
        return self.assets.get(name, "")

    def find_asset_url(self, match: Callable[[str], bool]) -> str:
        return next((url for name, url in self.assets.items() if match(name)), "")


def parse_release(data: Any) -> Release | None:
    """Ответ releases/latest → Release; None — ответ без тега."""
    if not isinstance(data, dict):
        return None
    tag = safe_str(data.get("tag_name")).strip()
    if not tag:
        return None
    assets = {
        safe_str(a.get("name")): safe_str(a.get("browser_download_url"))
        for a in data.get("assets") or []
        if isinstance(a, dict) and a.get("name") and a.get("browser_download_url")
    }
    return Release(tag=tag, page_url=safe_str(data.get("html_url")), assets=assets)


async def latest_release(client: httpx.AsyncClient, api_url: str,
                         headers: dict[str, str] | None = None) -> Release | None:
    """Последний релиз. HTTP-ошибки (лимит API, 5xx) — исключением, не «нет версии»."""
    res = await get_ok(client, api_url, headers=headers or GITHUB_HEADERS)
    return parse_release(res.json())
