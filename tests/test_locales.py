"""Полнота локализаций: каждое поле Strings переведено, плейсхолдеры совпадают.

Пропущенный ключ иначе молча даёт пустую надпись (Strings заполняет только
известные поля и оставляет "" для остальных)."""

import json
import string
from dataclasses import fields
from pathlib import Path

import pytest

from i18n import Strings

LOCALE_DIR = Path(__file__).resolve().parent.parent / "locale"
FIELDS = {f.name for f in fields(Strings)}


def _load(lang: str) -> dict:
    return json.loads((LOCALE_DIR / f"{lang}.json").read_text(encoding="utf-8-sig"))


def _placeholders(text: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(text) if name}


@pytest.mark.parametrize("lang", ["en", "ru"])
def test_every_string_field_is_translated(lang):
    data = _load(lang)
    missing = sorted(name for name in FIELDS if not str(data.get(name, "")).strip())
    unknown = sorted(k for k in set(data) - FIELDS if not k.startswith("_"))   # _name — служебное
    assert not missing, f"{lang}.json: нет перевода для {missing}"
    assert not unknown, f"{lang}.json: ключи без поля Strings {unknown}"


def test_placeholders_match_between_languages():
    en, ru = _load("en"), _load("ru")
    differ = {k: (_placeholders(en[k]), _placeholders(ru[k]))
              for k in FIELDS & en.keys() & ru.keys()
              if _placeholders(en[k]) != _placeholders(ru[k])}
    assert not differ, differ


@pytest.mark.parametrize("content", [None, b"{broken", b"[]"], ids=["bom", "broken", "not-object"])
def test_locale_with_bom_loads_and_broken_falls_back_to_english(tmp_path, monkeypatch, content):
    """Блокнот сохраняет с BOM — локаль читается; битая — английский, а не
    пустой интерфейс (план 2, шаг 5.7)."""
    import shutil
    from types import SimpleNamespace

    from i18n import Locale
    shutil.copy(LOCALE_DIR / "en.json", tmp_path / "en.json")
    ru = (LOCALE_DIR / "ru.json").read_bytes()
    (tmp_path / "ru.json").write_bytes(b"\xef\xbb\xbf" + ru if content is None else content)
    monkeypatch.setattr(Locale, "_paths", SimpleNamespace(locale_dir=str(tmp_path)))
    monkeypatch.setattr(Locale, "_cache", {})
    monkeypatch.setattr(Locale, "_available_cache", None)

    strings = Locale.load("ru")

    expected = json.loads(ru if content is None else (LOCALE_DIR / "en.json").read_bytes())
    assert strings.btn_open_log == expected["btn_open_log"]
    # Повторный вызов (на каждое событие прогресса) — из кэша, без чтения файла.
    (tmp_path / "ru.json").unlink()
    assert Locale.load("ru") is strings
