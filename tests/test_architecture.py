"""Границы слоёв — проверка по AST (импорты, включая TYPE_CHECKING, и обращения).

config — нижний слой; managers не знают про UI; экраны работают через фасады
(оркестратор, HistoryService), а не через менеджер загрузок и репозиторий.
"""

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# слой → запрещённые модули (сам модуль и его подмодули)
FORBIDDEN_IMPORTS = {
    "config":   ("state", "managers", "controllers", "screens", "ctypes"),
    "managers": ("flet", "controllers", "screens"),
    "screens":  ("managers.download_manager", "managers.download_repository",
                 "services", "httpx", "subprocess"),
}
FORBIDDEN_SCREEN_ATTRS = {"_dm", "_db", "dm", "db"}
# модуль → запрещённые модули: хранилище истории не разбирает торренты —
# ключ контента приносит событие (его считает провайдер).
FORBIDDEN_MODULE_IMPORTS = {
    "managers/download_repository.py": ("managers.providers",),
}


def _modules(layer: str) -> list[Path]:
    return sorted((ROOT / layer).rglob("*.py"))


def _imports(tree: ast.AST) -> list[tuple[int, str]]:
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [(node.lineno, alias.name) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.append((node.lineno, node.module))
    return found


def _violates(module: str, forbidden: tuple[str, ...]) -> bool:
    return any(module == f or module.startswith(f + ".") for f in forbidden)


@pytest.mark.parametrize("layer", sorted(FORBIDDEN_IMPORTS))
def test_layer_imports(layer):
    problems = [
        f"{path.relative_to(ROOT)}:{line} imports {module}"
        for path in _modules(layer)
        for line, module in _imports(ast.parse(path.read_text(encoding="utf-8")))
        if _violates(module, FORBIDDEN_IMPORTS[layer])
    ]
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("module", sorted(FORBIDDEN_MODULE_IMPORTS))
def test_module_imports(module):
    path = ROOT / module
    problems = [f"{module}:{line} imports {name}"
                for line, name in _imports(ast.parse(path.read_text(encoding="utf-8")))
                if _violates(name, FORBIDDEN_MODULE_IMPORTS[module])]
    assert not problems, "\n".join(problems)


def test_screens_do_not_touch_manager_or_repository():
    """Ни self._dm/_db, ни svc.dm/svc.db: только фасады загрузок и истории."""
    problems = [
        f"{path.relative_to(ROOT)}:{node.lineno} .{node.attr}"
        for path in _modules("screens")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_SCREEN_ATTRS
    ]
    assert not problems, "\n".join(problems)


def test_checker_catches_violations():
    """Сам тест не пустышка: запрещённый импорт и обращение распознаются."""
    tree = ast.parse("import managers.download_manager\nfrom httpx import get\nself._dm.cancel()")
    assert [m for _, m in _imports(tree)
            if _violates(m, FORBIDDEN_IMPORTS["screens"])] == ["managers.download_manager",
                                                               "httpx"]
    assert any(isinstance(n, ast.Attribute) and n.attr == "_dm" for n in ast.walk(tree))


def test_managers_do_not_translate():
    """Перевод — при отрисовке: managers передают ключи (Msg), а не текст.
    Исключение — config_manager (выбор языка), до шага 9.4."""
    problems = [
        f"{path.relative_to(ROOT)}:{line} imports {module}"
        for path in _modules("managers") if path.name != "config_manager.py"
        for line, module in _imports(ast.parse(path.read_text(encoding="utf-8")))
        if _violates(module, ("i18n",))
    ]
    assert not problems, "\n".join(problems)
