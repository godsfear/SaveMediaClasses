"""
managers/snapshot.py — неизменяемый снимок параметров загрузки.

Снимок = общие для всех провайдеров поля + options — опции КОНКРЕТНОГО
провайдера (frozen-dataclass, наследник ProviderOptions; класс объявляет сам
провайдер). Ядро (менеджер, оркестратор, история) знает только общие поля:
новый провайдер приносит свои опции, ничего не меняя здесь.

Зависит только от stdlib и нижнего слоя config (AppState — под TYPE_CHECKING).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields, replace
from typing import TYPE_CHECKING, Any

from config import proxy_url as _proxy_url, redact_proxy, safe_str

if TYPE_CHECKING:
    from state import AppState

# Формат params в истории: 2 — {"v": 2, общие поля…, "options": {…}};
# без "v" — плоский словарь (записи ≤ 1.2.x: все поля снимка в корне).
PARAMS_VERSION = 2


@dataclass(frozen=True)
class ProviderOptions:
    """Опции провайдера в снимке. Подкласс — frozen-dataclass с дефолтами у
    всех полей (старые/частичные записи истории не должны ронять разбор)."""

    @classmethod
    def from_state(cls, state: "AppState") -> "ProviderOptions":
        return cls()

    @classmethod
    def from_params(cls, raw: Any) -> "ProviderOptions":
        """Из сохранённого словаря: только известные поля (лишние — от других
        провайдеров или старых версий — игнорируются)."""
        raw = raw if isinstance(raw, dict) else {}
        valid = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in raw.items() if k in valid})

    def with_live(self, state: "AppState") -> "ProviderOptions":
        """Поля, которые повтор/раздача берут из ТЕКУЩИХ настроек (после сбоя
        пользователь мог, например, включить cookies). По умолчанию — нет таких."""
        return self

    def tags(self) -> list[str]:
        """Ключи Strings тегов записи в истории (mp3, cookies, …)."""
        return []

    def proxy_tag(self, url: str) -> str:
        """Ключ тега прокси записи: через прокси идёт вся загрузка."""
        return "tag_proxy"

    def result_folder(self, download_path: str, extractor: str) -> str:
        """Папка, куда легли файлы (для «Открыть папку» в истории)."""
        return download_path


@dataclass(frozen=True)
class DownloadSnapshot:
    """Неизменяемая копия параметров загрузки.
    Изменение настроек во время загрузки не затрагивает уже запущенные задачи."""
    url:           str
    download_path: str = ""
    proxy_enabled: bool = False
    proxy_address: str = ""
    # Режим жизненного цикла: раздача (бессрочная, без слота) — им живут
    # менеджер и история, поэтому он общий, а не опция провайдера.
    seed:          bool = False
    options:       ProviderOptions = ProviderOptions()
    # Раздача: локальный .torrent, проверенный перед стартом (magnet — его
    # сохранённые метаданные). url остаётся ссылкой записи: по ней менеджер
    # узнаёт идущую раздачу. В историю не пишется.
    seed_torrent:  str = ""

    @property
    def proxy_url(self) -> str | None:
        """Адрес прокси снимка; None — без прокси (правило — как у настроек)."""
        return _proxy_url(self.proxy_enabled, self.proxy_address)

    @classmethod
    def from_state(cls, state: "AppState", url: str,
                   options_cls: type[ProviderOptions] = ProviderOptions) -> "DownloadSnapshot":
        """Снимок текущих настроек для провайдера с опциями options_cls."""
        return cls(url=url, download_path=state.download_path,
                   proxy_enabled=state.proxy_enabled, proxy_address=state.proxy_address,
                   options=options_cls.from_state(state))

    def with_live(self, state: "AppState") -> "DownloadSnapshot":
        """Повтор/раздача из истории: прокси и «живые» опции — из текущих
        настроек; формат, путь и шаблоны — из исходного снимка."""
        return replace(self, proxy_enabled=state.proxy_enabled,
                       proxy_address=state.proxy_address,
                       options=self.options.with_live(state))

    def tags(self) -> list[str]:
        """Ключи Strings тегов записи в истории."""
        return [*self.options.tags(),
                *([self.options.proxy_tag(self.url)] if self.proxy_url else [])]

    def result_folder(self, extractor: str) -> str:
        """Папка с результатом («Открыть папку» в истории)."""
        return self.options.result_folder(self.download_path, extractor)

    # ── Сохранение в историю ──────────────────────────────────────────────────

    def to_params(self) -> dict[str, Any]:
        """params для БД (url хранится отдельной колонкой). Адрес прокси — без
        логина и пароля: повтор и раздача берут прокси из текущих настроек
        (with_live), тегу «прокси» хватает непустого адреса."""
        return {"v": PARAMS_VERSION, "download_path": self.download_path,
                "proxy_enabled": self.proxy_enabled,
                "proxy_address": redact_proxy(self.proxy_address),
                "seed": self.seed, "options": asdict(self.options)}

    @classmethod
    def from_params(cls, url: str, params: Any,
                    options_cls: type[ProviderOptions] = ProviderOptions) -> "DownloadSnapshot":
        """Снимок из params истории — новый формат или плоский (≤ 1.2.x: поля
        опций лежат в корне под теми же именами). Отсутствующее — дефолты."""
        params = params if isinstance(params, dict) else {}
        raw_options = params.get("options") if params.get("v") == PARAMS_VERSION else params
        return cls(
            url=url,
            download_path=safe_str(params.get("download_path")),
            proxy_enabled=bool(params.get("proxy_enabled", False)),
            proxy_address=safe_str(params.get("proxy_address")),
            seed=bool(params.get("seed", False)),
            options=options_cls.from_params(raw_options),
        )
