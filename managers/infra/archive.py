"""Установка файлов инструментов «всё или ничего»: из zip-архива или уже
подготовленные в staging (одиночный бинарник) — один путь замены через *.bak."""

from __future__ import annotations

import os
import shutil
import tempfile
import time
import zipfile
from typing import Iterable

from app_logging import get_logger

_log = get_logger("tools")


def install_members_from_zip(zip_path: str, dest_dir: str,
                             members: Iterable[str]) -> list[str]:
    """Положить в dest_dir файлы архива с базовыми именами из members.

    Имя сравнивается без учёта регистра и без каталогов архива (путь внутри
    архива не используется — выход за dest_dir невозможен). Порядок:
      1. распаковка во временную папку внутри dest_dir (тот же диск);
      2. найдены ВСЕ members — иначе ошибка, установленное не тронуто;
      3. замена по одному: старый файл → *.bak, новый → на место; при сбое
         уже заменённые возвращаются из *.bak.
    Работающий exe Windows переименовать даёт, а перезаписать — нет, поэтому
    старая копия уходит в *.bak (её удалим при следующей установке).
    Возвращает пути установленных файлов."""
    wanted = {m.lower() for m in members}
    os.makedirs(dest_dir, exist_ok=True)
    staging = tempfile.mkdtemp(prefix=".staging-", dir=dest_dir)
    try:
        found: dict[str, str] = {}
        with zipfile.ZipFile(zip_path) as zf:
            for name in zf.namelist():
                base = os.path.basename(name).lower()
                if base in wanted and base not in found:
                    target = os.path.join(staging, base)
                    with zf.open(name) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    found[base] = target
        missing = wanted - found.keys()
        if missing:
            raise RuntimeError(f"Not found in archive: {', '.join(sorted(missing))}")
        return install_staged(found, dest_dir)
    finally:
        remove_tree(staging)


def remove_tree(path: str, attempts: int = 5, pause: float = 0.1) -> bool:
    """Удалить папку с несколькими попытками: антивирус ненадолго держит только
    что записанный или запущенный exe. False — папка осталась (её уберёт
    следующее обновление)."""
    for attempt in range(attempts):
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            return True
        if attempt + 1 < attempts:
            time.sleep(pause)
    _log.debug("Could not remove %s (in use?)", path)
    return False


def install_staged(staged: dict[str, str], dest_dir: str) -> list[str]:
    """Заменить в dest_dir файлы {имя: подготовленный путь} «всё или ничего»:
    старый → *.bak (работающий exe Windows переименовать даёт, перезаписать —
    нет), новый — на место; при сбое уже заменённые возвращаются из *.bak.
    staged должен лежать на том же диске (staging внутри dest_dir)."""
    # (dest, backup или None, новый уже на месте) — запись появляется ДО замены,
    # чтобы откат вернул старый файл, даже если сломалась именно эта замена.
    done: list[list] = []
    try:
        for base, src in staged.items():
            dest = os.path.join(dest_dir, base)
            backup = None
            if os.path.exists(dest):
                backup = dest + ".bak"
                _remove_quietly(backup)           # остаток прошлой установки
                os.replace(dest, backup)
            done.append([dest, backup, False])
            os.replace(src, dest)
            done[-1][2] = True
    except OSError:
        for dest, backup, placed in reversed(done):   # откат: комплект не смешиваем
            if placed:
                _remove_quietly(dest)
            if backup:
                os.replace(backup, dest)
        raise
    for _dest, backup, _placed in done:
        if backup:
            _remove_quietly(backup)               # занят работающим exe — удалим потом
    return [dest for dest, _backup, _placed in done]


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        _log.debug("Could not remove %s (in use?)", path, exc_info=True)
