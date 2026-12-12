"""Единая политика поиска внешних исполняемых файлов.

Системная установка всегда имеет приоритет. Управляемая приложением копия из
``tools`` используется только как fallback. Временное предпочтение managed-
копии включается менеджером инструментов, если системная версия устарела и не
смогла обновиться.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from enum import Enum
from typing import Mapping

from config.tooling import InstallationDetector, ToolingConfig
from managers.infra.process import without_embedded_python


def find_executable(filename: str, folders: list[str]) -> str:
    """Исполняемый файл инструмента в папках PATH или ''.

    Windows: только «<имя>.exe» — shutil.which взял бы и .cmd/.bat по PATHEXT,
    а их запускает cmd.exe: ссылка с «"&…&"» выполнила бы команду. Везде —
    только абсолютные папки: exe из текущей или относительной папки не
    «системный»."""
    absolute = [folder for folder in folders if os.path.isabs(folder)]
    if os.name == "nt":
        return next((path for folder in absolute
                     if os.path.isfile(path := os.path.join(folder, filename + ".exe"))), "")
    path = shutil.which(filename, path=os.pathsep.join(absolute)) or ""
    return path if os.path.isabs(path) else ""


class ToolOrigin(str, Enum):
    SYSTEM = "system"
    MANAGED = "managed"
    MISSING = "missing"


@dataclass(frozen=True)
class ToolLocation:
    path: str = ""
    origin: ToolOrigin = ToolOrigin.MISSING
    manager: str = ""   # "winget" / "uv" для package-managed executable
    package_id: str = ""

    @property
    def found(self) -> bool:
        return bool(self.path)


class ToolResolver:
    """Ищет инструменты и формирует PATH дочерних процессов по одной политике."""

    def __init__(
        self,
        paths,
        detectors: Mapping[str, InstallationDetector] | None = None,
    ) -> None:
        self._paths = paths
        self._ext = ".exe" if os.name == "nt" else ""
        self._managed_overrides: set[str] = set()
        self.configure(detectors or ToolingConfig().detectors)

    def configure(self, detectors: Mapping[str, InstallationDetector]) -> None:
        """Заменить декларативные правила определения package manager."""
        self._detectors = dict(detectors)

    def managed_path(self, filename: str) -> str:
        return os.path.join(str(self._paths.tools_dir), f"{filename}{self._ext}")

    def _managed_dirs(self) -> list[str]:
        """Папки управляемых копий: своя (tools_dir, туда ставятся обновления)
        и — если данные переехали в профиль — <программа>\\tools (только чтение)."""
        dirs = [str(self._paths.tools_dir)]
        beside = os.path.join(str(self._paths.app_dir), "tools")
        if self._path_key(beside) != self._path_key(dirs[0]):
            dirs.append(beside)
        return dirs

    def executable(self, name: str) -> str:
        """Системная программа (менеджер пакетов) — абсолютный путь или ''.
        Только папки PATH: по голому имени Windows сначала искала бы в папке
        программы (там мог оказаться одноимённый exe). Абсолютный путь из
        конфига — как есть, если файл на месте."""
        if os.path.isabs(name):
            return name if os.path.isfile(name) else ""
        stem = name[:-4] if name.lower().endswith(".exe") else name
        return find_executable(stem, self._system_path_entries())

    def managed(self, filename: str) -> ToolLocation:
        for folder in self._managed_dirs():
            path = os.path.join(folder, f"{filename}{self._ext}")
            if os.path.isfile(path) and os.path.getsize(path) > 0:
                return ToolLocation(path, ToolOrigin.MANAGED)
        return ToolLocation()

    def system(self, filename: str) -> ToolLocation:
        # Не считаем tools/app частью системы, даже если пользователь ранее
        # добавил их в PATH: иначе источник инструмента определялся бы неверно.
        path = find_executable(filename, self._system_path_entries())
        if not path:
            return ToolLocation()
        manager, package_id = self._package_details(path)
        return ToolLocation(path, ToolOrigin.SYSTEM, manager, package_id)

    def resolve(self, filename: str) -> ToolLocation:
        if filename in self._managed_overrides:
            managed = self.managed(filename)
            if managed.found:
                return managed
            self._managed_overrides.discard(filename)
        system = self.system(filename)
        return system if system.found else self.managed(filename)

    def prefer_managed(self, filename: str, enabled: bool = True) -> None:
        if enabled:
            self._managed_overrides.add(filename)
        else:
            self._managed_overrides.discard(filename)

    @property
    def managed_overrides(self) -> list[str]:
        """Имена, для которых сейчас выбрана managed-копия (персистится в state)."""
        return sorted(self._managed_overrides)

    def process_env(self) -> dict[str, str]:
        """Окружение для CLI: исходный системный PATH первым, fallback-папки после."""
        env = without_embedded_python(os.environ)
        entries = list(self._system_path_entries())
        known = {self._path_key(path) for path in entries}
        # Папки программы в PATH нет: она осталась от первой версии
        # (инструменты в корне), а exe, оказавшийся там, перехватывал бы запуски.
        for extra in self._managed_dirs():
            if extra and self._path_key(extra) not in known:
                entries.append(extra)
                known.add(self._path_key(extra))
        env["PATH"] = os.pathsep.join(entries)
        return env

    def _system_path_entries(self) -> list[str]:
        excluded = {
            *(self._path_key(folder) for folder in self._managed_dirs()),
            self._path_key(str(self._paths.app_dir)),
        }
        return [
            entry for entry in os.environ.get("PATH", "").split(os.pathsep)
            if entry and self._path_key(entry) not in excluded
        ]

    @staticmethod
    def _path_key(path: str) -> str:
        return os.path.normcase(os.path.abspath(os.path.expandvars(path.strip('"'))))

    def _package_details(self, path: str) -> tuple[str, str]:
        strategies = {
            "resolved_link_parent": self._detect_resolved_link_parent,
            "bin_directory": self._detect_bin_directory,
        }
        for manager, detector in self._detectors.items():
            strategy = strategies.get(detector.kind)
            package_id = strategy(path, detector) if strategy is not None else ""
            if package_id:
                return manager, package_id
        return "", ""

    @staticmethod
    def _detect_resolved_link_parent(path: str, detector: InstallationDetector) -> str:
        """ID пакета берётся из имени папки пакета в пути цели launcher/symlink."""
        normalized = os.path.abspath(path).replace("\\", "/").casefold()
        fragments = [f.replace("\\", "/").casefold()
                     for f in detector.path_fragment.split("|") if f]   # «|» — несколько
        if not any(f in normalized for f in fragments) or not detector.target_marker:
            return ""

        target = os.path.realpath(path).replace("\\", "/")
        marker = detector.target_marker.casefold()
        # Папка пакета — ближайший предок с маркером: бинарник может лежать глубже
        # (Gyan.FFmpeg: <package>/ffmpeg-8.0-full_build/bin/ffmpeg.exe).
        for package_dir in reversed(target.rstrip("/").split("/")[:-1]):
            marker_index = package_dir.casefold().find(marker)
            if marker_index > 0:
                return package_dir[:marker_index]
        return ""

    @staticmethod
    def _detect_bin_directory(path: str, detector: InstallationDetector) -> str:
        """Executable в настроенной bin-папке; package ID равен имени launcher."""
        configured = os.environ.get(detector.bin_env_var) if detector.bin_env_var else ""
        bin_dir = configured or detector.default_bin_dir
        if not bin_dir:
            return ""
        bin_dir = os.path.expanduser(os.path.expandvars(bin_dir))
        actual = os.path.normcase(os.path.dirname(os.path.abspath(path)))
        expected = os.path.normcase(os.path.abspath(bin_dir))
        if actual != expected:
            return ""
        return os.path.splitext(os.path.basename(path))[0]
