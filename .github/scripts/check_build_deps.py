"""Сверка пакетов собранного приложения с uv.lock.

flet build ставит runtime-зависимости сам (pip по project.dependencies), а
тесты идут на версиях из uv.lock. Скрипт падает, если они разошлись:
  • каждая *.dist-info в site-packages сборки совпадает по версии с lock;
  • каждый пакет lock, чей маркер окружения истинен здесь, есть в сборке.

Запуск: python check_build_deps.py <site-packages> <requirements.txt из uv export>
"""

import re
import sys
from pathlib import Path

from packaging.requirements import Requirement


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def locked(requirements: Path) -> dict[str, tuple[str, bool]]:
    """{имя: (версия, нужен_ли_в_этом_окружении)} из `uv export`. Маркеры
    вычисляются для ТЕКУЩЕГО интерпретатора: в CI это Python из
    .python-version (uv run), тот же, что упаковывает flet build."""
    result = {}
    for line in requirements.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "-")):
            continue
        req = Requirement(line)
        version = next(iter(req.specifier)).version
        needed = req.marker.evaluate() if req.marker else True
        result[_norm(req.name)] = (version, needed)
    return result


def built(site_packages: Path) -> dict[str, str]:
    """{имя: версия} по каталогам *.dist-info сборки."""
    result = {}
    for info in site_packages.glob("*.dist-info"):
        name, _, version = info.name[: -len(".dist-info")].rpartition("-")
        result[_norm(name)] = version
    return result


def main(site_packages: str, requirements: str) -> int:
    lock, build = locked(Path(requirements)), built(Path(site_packages))
    problems = []
    for name, version in sorted(build.items()):
        if name not in lock:
            problems.append(f"{name}=={version}: есть в сборке, нет в uv.lock")
        elif lock[name][0] != version:
            problems.append(f"{name}: в сборке {version}, в uv.lock {lock[name][0]}")
    for name, (version, needed) in sorted(lock.items()):
        if needed and name not in build:
            problems.append(f"{name}=={version}: есть в uv.lock, нет в сборке")
    for problem in problems:
        print(problem)
    print(f"{len(build)} пакетов в сборке, расхождений: {len(problems)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:3]))
