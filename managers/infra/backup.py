"""Отложенные испорченные файлы данных (config.json, база истории) — в подпапку
backup/ папки данных: не смешиваются с рабочими файлами, и локальная сборка из
рабочей папки их не упакует (backup — в tool.flet.app.exclude)."""

from __future__ import annotations

import os
import time

BACKUP_DIRNAME = "backup"


def aside_path(path: str, tag: str) -> str:
    """Путь <папка файла>/backup/<имя>.<tag>-<время>; папка создаётся
    (OSError — отложить нельзя, решает вызывающий)."""
    folder = os.path.join(os.path.dirname(os.path.abspath(path)), BACKUP_DIRNAME)
    os.makedirs(folder, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return os.path.join(folder, f"{os.path.basename(path)}.{tag}-{stamp}")
