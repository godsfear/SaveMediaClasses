"""Исполнение декларативных манифестов системных пакетных менеджеров."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from typing import Callable, Iterable, Mapping

from config.tooling import PackageManagerDef, ToolingConfig


def _parse_no_version(output: str, package_id: str) -> str | None:
    return ""


def _parse_winget_table(output: str, package_id: str) -> str | None:
    """Разобрать локализованную таблицу winget по стабильному package ID.
    '' — обновлений для пакета нет (его нет в таблице; или таблицы нет вовсе —
    winget с кодом 0 пишет лишь «Не найдены установленные пакеты…»); None —
    пакет в выводе есть, а таблицы нет (формат winget изменился): «неизвестно»,
    а не «актуален»."""
    lines = output.splitlines()
    expected = package_id.casefold()
    # Строка-разделитель под заголовком — из дефисов на любом языке интерфейса.
    if not any(len(line.strip()) >= 3 and set(line.strip()) == {"-"} for line in lines):
        return None if expected in output.casefold() else ""
    for line in lines:
        tokens = line.split()
        folded = [token.casefold() for token in tokens]
        if expected not in folded:
            continue
        # После ID: installed, available, source. Установленная версия бывает
        # диапазоном («< 7.1») — знак отдельным токеном, его пропускаем.
        rest = [t for t in tokens[folded.index(expected) + 1:] if t not in ("<", ">")]
        if len(rest) >= 3:
            return rest[1]
    return ""


_VERSION_PARSERS: Mapping[str, Callable[[str, str], str]] = {
    "none": _parse_no_version,
    "winget_table": _parse_winget_table,
}


def uv_requirement_with_extras(receipt: str, package_id: str, extras: Iterable[str]) -> str:
    """«пакет[extras]» для uv tool install, если в установке не хватает extras.

    '' — хватит обычного uv tool upgrade: всё уже есть, или установка особая —
    плагины (--with), закреплённая версия, git, свой Python или параметры.
    install записал бы её заново и молча потерял это. receipt — содержимое
    uv-receipt.toml этой установки."""
    try:
        tool = tomllib.loads(receipt)["tool"]
        requirement, = tool["requirements"]
        plain = (set(tool) <= {"requirements", "entrypoints"}
                 and set(requirement) <= {"name", "extras"}
                 and requirement["name"] == package_id)
        present = set(requirement.get("extras", ()))
    except (ValueError, KeyError, TypeError, AttributeError):
        return ""       # формат uv изменился — обновляем как раньше
    wanted = present | set(extras)
    return f"{package_id}[{','.join(sorted(wanted))}]" if plain and wanted != present else ""


@dataclass
class ManifestPackageManagerAdapter:
    """Общий адаптер: команды берутся из PackageManagerDef, не из Python-кода."""

    name: str
    manifest: PackageManagerDef

    def check_command(self, proxy_url: str | None) -> list[str]:
        if not self.manifest.check.args:
            return []
        return self.manifest.check.render(
            self.manifest.executable,
            {"proxy_url": proxy_url or ""},
        )

    def upgrade_command(self, package_id: str) -> list[str]:
        if not self.manifest.upgrade.args or not package_id:
            return []
        return self.manifest.upgrade.render(
            self.manifest.executable,
            {"package_id": package_id},
        )

    def parse_available_version(self, output: str, package_id: str) -> str | None:
        """Доступная версия; '' — обновлений нет; None — вывод не распознан."""
        parser = _VERSION_PARSERS.get(self.manifest.version_parser)
        return parser(output, package_id) if parser is not None else ""


def package_manager_for(
    name: str,
    manifests: Mapping[str, PackageManagerDef] | None = None,
) -> ManifestPackageManagerAdapter | None:
    source = manifests if manifests is not None else ToolingConfig().package_managers
    manifest = source.get(name)
    if manifest is None or not manifest.executable:
        return None
    return ManifestPackageManagerAdapter(name, manifest)
