"""HTTP-помощники для менеджеров."""

from __future__ import annotations

import httpx


async def get_ok(client: httpx.AsyncClient, url: str, **kwargs) -> httpx.Response:
    """GET, который считает ответ 4xx/5xx ошибкой (HTTPStatusError).

    Без проверки статуса страница ошибки сервера (например, 503 от gyan.dev)
    принималась бы за данные — так HTML показывался как «версия ffmpeg»."""
    response = await client.get(url, **kwargs)
    response.raise_for_status()
    return response
