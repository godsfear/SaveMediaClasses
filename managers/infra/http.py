"""HTTP-помощники для менеджеров."""

from __future__ import annotations

import os
from typing import Callable, Optional

import httpx

from app_logging import get_logger
from config import DOWNLOAD_CHUNK_SIZE, safe_int


async def get_ok(client: httpx.AsyncClient, url: str, **kwargs) -> httpx.Response:
    """GET, который считает ответ 4xx/5xx ошибкой (HTTPStatusError).

    Без проверки статуса страница ошибки сервера (например, 503 от gyan.dev)
    принималась бы за данные — так HTML показывался как «версия ffmpeg»."""
    response = await client.get(url, **kwargs)
    response.raise_for_status()
    return response


async def stream_to_file(
    client: httpx.AsyncClient,
    url: str,
    dest_path: str,
    on_progress: Callable[[Optional[float]], None],
    chunk_size: int = DOWNLOAD_CHUNK_SIZE,
) -> str:
    """
    Скачать url в dest_path потоково, отдавая прогресс 0..1 через on_progress.
    Пишет во временный .part, проверяет непустоту, атомарно заменяет.
    При ошибке удаляет временный файл и пробрасывает исключение.
    """
    temp_path = dest_path + ".part"
    try:
        if os.path.exists(temp_path):
            os.remove(temp_path)

        downloaded = 0
        async with client.stream("GET", url) as res:
            res.raise_for_status()
            total = safe_int(res.headers.get("content-length", "0"))
            with open(temp_path, "wb") as f:
                async for chunk in res.aiter_bytes(chunk_size=chunk_size):
                    if not chunk:
                        continue
                    f.write(chunk)
                    downloaded += len(chunk)
                    if total > 0:
                        on_progress(min(downloaded / total, 1.0))

        if not os.path.exists(temp_path) or os.path.getsize(temp_path) == 0:
            raise RuntimeError(f"Downloaded empty file: {os.path.basename(dest_path)}")

        os.replace(temp_path, dest_path)
        return dest_path

    except Exception:
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            get_logger("tools").debug("Failed to remove %s", temp_path, exc_info=True)
        raise
