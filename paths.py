"""
paths.py — единый источник путей приложения.

AppPaths — неизменяемый инстанс, создаётся ОДИН раз при старте процесса (main.py)
через AppPaths.detect() и раздаётся объектам через DI (Services.create → svc.paths).

Правило: никто не вычисляет пути сам и не дёргает статические методы — все
берут готовый инстанс из Services. Это даёт единственный источник истины
и тестируемость (в тестах можно подставить AppPaths(app_dir=tmp_path)).
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

APP_NAME = "savemediaclasses"


def known_downloads_dir() -> str:
    """Папка «Загрузки» пользователя: на Windows — путь известной папки
    FOLDERID_Downloads (её переносят на другой диск через «Свойства →
    Расположение»), иначе или при сбое — %USERPROFILE%\\Downloads."""
    fallback = os.path.join(os.path.expanduser("~"), "Downloads")
    if os.name != "nt":
        return fallback
    try:
        import ctypes
        import uuid
        folder_id = ctypes.create_string_buffer(
            uuid.UUID("374DE290-123F-4565-9164-39C4925E467B").bytes_le, 16)
        path = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(folder_id, 0, None,
                                                      ctypes.byref(path)) != 0:
            return fallback
        try:
            return path.value or fallback
        finally:
            ctypes.windll.ole32.CoTaskMemFree(path)
    except (OSError, AttributeError, ValueError):
        return fallback


# Папка загрузки по умолчанию (не сохраняется, пока равна этому значению:
# перенесённые «Загрузки» подхватываются при следующем запуске).
DEFAULT_DOWNLOAD_PATH = known_downloads_dir()

@dataclass(frozen=True)
class AppPaths:
    """Все пути приложения, производные от app_dir.

    app_dir  — корень рядом с .exe/исходниками (портативный режим: config.json,
               база и tools здесь, если папка записываемая).
    data_dir — записываемая база для скачиваемых инструментов. Совпадает с app_dir,
               когда тот доступен для записи (портативный режим), иначе — папка в
               профиле пользователя (Linux/macOS, либо Windows в Program Files).
               None означает «вывести из app_dir» (поведение по умолчанию в тестах).
    """

    app_dir: Path
    data_dir: Path | None = None
    # Данные скопированы из этой папки (она стала только для чтения) — старт
    # сообщает пользователю, где теперь его настройки и история.
    data_moved_from: Path | None = None
    # В этой папке (портативной, только для чтения) данные новее выбранных —
    # старт сообщает, что используются более старые.
    data_stale_from: Path | None = None
    # Изменились и портативная папка, и её копия в профиле: выбрана
    # портативная, данные профиля отложены в эту папку — старт сообщает о ней.
    data_conflict_with: Path | None = None
    # Портативная папка (эта) только для чтения, а профиль — копия ДРУГОЙ
    # папки: используются чужие данные — старт сообщает пути обеих.
    data_foreign_from: Path | None = None

    # ── Фабрика ───────────────────────────────────────────────────────────────

    @classmethod
    def detect(cls) -> "AppPaths":
        """Определить корневую папку: рядом с .exe (flet build) или рядом с исходниками.

        data_dir выбирается так: если app_dir доступен для записи — используем его
        (портативный режим). Иначе уходим в пользовательский data-dir, чтобы
        установка инструментов работала там, где папка программы только на чтение.
        """
        base = cls._flet_build_dir() or Path(__file__).resolve().parent
        data = cls._choose_data_dir(base)
        user = cls.user_data_dir()
        conflict = None
        if data == base and cls._copy_of(user, base) and cls._changed_since_copy(user, user):
            # Изменились обе копии: работаем в портативной, данные профиля —
            # в его backup/conflict-<время> (сообщение один раз: профиль больше
            # не копия; станет только для чтения — скопируется заново).
            conflict = cls._set_aside(user)
        moved = data != base and cls._copy_data(base, data)
        copy = data != base and cls._copy_of(data, base)
        stale = (data != base and not cls.dir_writable(base) and copy
                 and cls._changed_since_copy(base, data))
        foreign = (data != base and not cls.dir_writable(base) and not moved
                   and (base / "config.json").is_file() and cls._mark_of(data) is not None
                   and not copy)
        return cls(app_dir=base, data_dir=data, data_moved_from=base if moved else None,
                   data_stale_from=base if stale else None, data_conflict_with=conflict,
                   data_foreign_from=base if foreign else None)

    @classmethod
    def _choose_data_dir(cls, base: Path) -> Path:
        """Где живут данные пользователя. Сначала — там, где они УЖЕ есть
        (config.json) и куда можно писать: иначе при смене доступа к папке
        программы (антивирус блокировал запись при первом запуске, потом
        разрешил) настройки и история «пропадали», переехав в другую папку.
        Данных нет — рядом с программой, если она записываемая (портативный
        режим), иначе профиль пользователя."""
        user = cls.user_data_dir()
        if ((base / "config.json").is_file() and (user / "config.json").is_file()
                and cls._copy_of(user, base) and cls.dir_writable(user)):
            # Профиль — копия этой портативной папки (она была только для
            # чтения). Портативная (снова записываемая) — только если она
            # изменилась ПОСЛЕ копии: иначе её старые данные молча откатили бы
            # работу в профиле (R54). Сравнение «кто свежее» не годится —
            # выход из сессии с профилем записывает его и делает «свежее» (R91).
            if cls._changed_since_copy(base, user) and cls.dir_writable(base):
                return base
            return user
        for candidate in (base, user):
            if (candidate / "config.json").is_file() and cls.dir_writable(candidate):
                return candidate
        return base if cls.dir_writable(base) else user

    # Метка в профиле: из какой портативной папки скопированы данные. Профиль
    # (%LOCALAPPDATA%) общий для всех установок — правило «свежее» действует
    # только между папкой и её собственной копией.
    _COPY_MARK = "copied-from.txt"

    @classmethod
    def _mark_of(cls, target: Path) -> str | None:
        """Путь из метки копии в target или None — метки нет (профиль не копия
        или копия 1.6.0–1.7.0, ещё без меток)."""
        try:
            return (target / cls._COPY_MARK).read_text(encoding="utf-8").strip()
        except OSError:
            return None

    @classmethod
    def _copy_of(cls, target: Path, base: Path) -> bool:
        source = cls._mark_of(target)
        return bool(source) and (os.path.normcase(os.path.abspath(source))
                                 == os.path.normcase(os.path.abspath(base)))

    @classmethod
    def _changed_since_copy(cls, folder: Path, copy: Path) -> bool:
        """Данные folder изменились после копирования в профиль copy. Время
        копии — время изменения метки (пишется до файлов; формат метки тот
        же, что читают 1.7.1–1.8.0 после отката)."""
        try:
            copied_at = (copy / cls._COPY_MARK).stat().st_mtime
        except OSError:
            return False
        return cls._freshness(folder) > copied_at

    @classmethod
    def _set_aside(cls, copy: Path) -> "Path | None":
        """Данные профиля-копии — в его backup/conflict-<время>, метку — прочь.
        None — не вышло (сообщение повторится при следующем старте)."""
        import time
        folder = copy / "backup" / f"conflict-{time.strftime('%Y%m%d-%H%M%S')}"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            for name in (*cls._DATA_FILES, "savemedia.db-shm"):
                if (copy / name).is_file():
                    os.replace(copy / name, folder / name)
            (copy / cls._COPY_MARK).unlink(missing_ok=True)
        except OSError:
            return None
        return folder

    @staticmethod
    def _freshness(folder: Path) -> float:
        """Время последнего изменения данных папки: config.json не меняется,
        если сохранение заблокировано, а база — меняется."""
        times = [(folder / name).stat().st_mtime
                 for name in ("config.json", "savemedia.db", "savemedia.db-wal")
                 if (folder / name).is_file()]
        return max(times, default=0.0)

    # Что переносится в профиль, когда портативная папка стала только для чтения.
    _DATA_FILES = ("config.json", "cache.json", "savemedia.db", "savemedia.db-wal")
    _DATA_DIRS = ("torrents",)

    @classmethod
    def _copy_data(cls, base: Path, target: Path) -> bool:
        """Данные лежат в base, писать туда нельзя, а в target их ещё нет —
        скопировать (один раз: дальше config.json уже в target). Исходные не
        удаляем. Без копии пользователь видел бы пустые настройки и историю.
        Копия не удалась — работаем с чистого листа, как раньше."""
        if not (base / "config.json").is_file() or (target / "config.json").exists():
            return False
        import shutil
        try:
            target.mkdir(parents=True, exist_ok=True)
            (target / cls._COPY_MARK).write_text(str(base), encoding="utf-8")
            # Своя -wal/-shm профиля (сессию убили до первого сохранения)
            # накатилась бы на скопированную базу — прочь (R93).
            for name in ("savemedia.db-wal", "savemedia.db-shm"):
                (target / name).unlink(missing_ok=True)
            for name in cls._DATA_DIRS:
                if (base / name).is_dir():
                    shutil.copytree(base / name, target / name, dirs_exist_ok=True)
            # Через временное имя (второй одновременный старт не увидит
            # недописанный файл); config.json — последним: он признак «данные
            # уже здесь».
            for name in sorted(cls._DATA_FILES, key=lambda n: n == "config.json"):
                if (base / name).is_file():
                    temp = target / f"{name}.copying"
                    shutil.copy2(base / name, temp)
                    os.replace(temp, target / name)
        except OSError:
            return False
        return True

    @staticmethod
    def _flet_build_dir() -> "Path | None":
        """Папка с .exe в сборке `flet build`.

        serious_python распаковывает КОД приложения в %APPDATA%\\...\\flet\\app
        и запускает оттуда, поэтому __file__ указывает не на папку с exe. Но
        рантайм (папка с exe) лежит на sys.path как <exe_dir>\\site-packages и т.п.,
        и в ней есть flutter_windows.dll — по нему её и находим, чтобы config.json,
        база и tools жили рядом с exe (а не в папке распаковки). Ресурсы кода
        (locale, pyproject.toml) ищутся рядом с модулями — см. locale_dir."""
        for entry in sys.path:
            try:
                parent = Path(entry).parent
            except Exception:
                continue
            if (parent / "flutter_windows.dll").exists():
                return parent
        return None

    # ── Пользовательский data-dir (фолбэк, когда app_dir только на чтение) ─────

    @staticmethod
    def user_data_dir() -> Path:
        """Папка в профиле пользователя по конвенции платформы."""
        if sys.platform == "win32":
            base = os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
            return Path(base) / APP_NAME
        if sys.platform == "darwin":
            return Path.home() / "Library" / "Application Support" / APP_NAME
        base = os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")
        return Path(base) / APP_NAME

    @staticmethod
    def dir_writable(path: Path) -> bool:
        """Можно ли создавать/писать файлы внутри path (создаёт его при необходимости)."""
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".write_test"
            probe.touch()
            probe.unlink()
            return True
        except Exception:
            return False

    # ── Производные пути ──────────────────────────────────────────────────────

    @property
    def _writable_base(self) -> Path:
        """База для файлов, в которые приложение пишет (config/db/log/tools).

        Совпадает с app_dir в портативном режиме; в профиле пользователя, если
        app_dir только на чтение (Linux/macOS, Windows в Program Files).
        """
        return self.data_dir or self.app_dir

    @property
    def config_file(self) -> Path:
        return self._writable_base / "config.json"

    @property
    def cache_file(self) -> Path:
        """Служебное состояние (версии инструментов, время проверки) — не настройки."""
        return self._writable_base / "cache.json"

    @property
    def db_file(self) -> Path:
        return self._writable_base / "savemedia.db"

    @property
    def log_file(self) -> Path:
        return self._writable_base / "savemedia.log"

    @property
    def update_marker(self) -> Path:
        """Метка неудачной установки обновления (пишет установщик, читает старт)."""
        return self._writable_base / "update_failed.json"

    @property
    def torrents_dir(self) -> Path:
        """Сохранённые .torrent раздаваемых записей (<infohash>.torrent): magnet
        после загрузки и для раздачи не ищет метаданные у пиров заново."""
        return self._writable_base / "torrents"

    @property
    def tools_dir(self) -> Path:
        """Записываемая папка для скачиваемых инструментов (data_dir, фолбэк — app_dir)."""
        return self._writable_base / "tools"

    @property
    def locale_dir(self) -> Path:
        """Переводы лежат рядом с КОДОМ (как pyproject.toml): в flet build — в app/.
        Папка exe для них не годится: там либо ничего нет (чистая установка — пустой
        интерфейс), либо копия от старой версии (новые строки пустые)."""
        return Path(__file__).resolve().parent / "locale"

    @property
    def assets_dir(self) -> Path:
        """Единый источник правды: папка ассетов приложения.

        - flet build: FLET_ASSETS_DIR (бандл-ассеты рантайма).
        - запуск из исходников: <app_dir>/assets.
        """
        env = os.environ.get("FLET_ASSETS_DIR")
        return Path(env) if env else self.app_dir / "assets"

    @property
    def icon(self) -> Path:
        """PNG-логотип/картинка приложения (тулбар, About, тело тоста).
        Единый источник — ассеты."""
        return self.assets_dir / "icon.png"

    @property
    def icon_ico(self) -> Path:
        """ICO для shell/реестра уведомлений (крупный PNG Windows игнорирует).
        Тот же единый источник — ассеты."""
        return self.assets_dir / "icon.ico"

    @property
    def pyproject(self) -> Path:
        """pyproject.toml лежит рядом с КОДОМ, а не с exe: flet build кладёт его
        в app/ вместе с модулями (app_dir там — папка exe, файла в ней нет)."""
        return Path(__file__).resolve().parent / "pyproject.toml"
