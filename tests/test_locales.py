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
