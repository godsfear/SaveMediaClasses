"""
paths.py — единый источник путей приложения.

AppPaths — неизменяемый инстанс, создаётся ОДИН раз при старте процесса (main.py):
AppPaths.detect() выбирает папки, prepare() (после мьютекса экземпляра) готовит
папку данных; дальше он раздаётся объектам через DI (Services.create → svc.paths).

Правило: никто не вычисляет пути сам и не дёргает статические методы — все
берут готовый инстанс из Services. Это даёт единственный источник истины
и тестируемость (в тестах можно подставить AppPaths(app_dir=tmp_path)).
"""

from __future__ import annotations

import os
import secrets
import stat
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path

APP_NAME = "savemediaclasses"


def known_downloads_dir() -> str:
    """Папка «Загрузки» пользователя: на Windows — путь известной папки
    FOLDERID_Downloads (её переносят на другой диск через «Свойства →
    Расположение»), иначе, при сбое или если она указывает на сам корень
    профиля (R143), — %USERPROFILE%\\Downloads."""
    fallback = os.path.join(os.path.expanduser("~"), "Downloads")
    path = _known_downloads_folder() if os.name == "nt" else ""
    return path if path and not is_unsafe_download_dir(path) else fallback


def _known_downloads_folder() -> str:
    """Путь FOLDERID_Downloads ('' — не удалось)."""
    try:
        import ctypes
        import uuid
        folder_id = ctypes.create_string_buffer(
            uuid.UUID("374DE290-123F-4565-9164-39C4925E467B").bytes_le, 16)
        path = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(folder_id, 0, None,
                                                      ctypes.byref(path)) != 0:
            return ""
        try:
            return path.value or ""
        finally:
            ctypes.windll.ole32.CoTaskMemFree(path)
    except (OSError, AttributeError, ValueError):
        return ""


def is_unsafe_download_dir(path) -> bool:
    """Путь — корень профиля пользователя или папка, откуда yt-dlp читает
    конфиг и плагины (в любом написании, через junction или короткое имя).
    Папкой загрузки такая быть не может: торрент положил бы туда
    .config\\yt-dlp.conf, yt-dlp\\config или yt-dlp-plugins, и yt-dlp
    исполнил бы их (R143)."""
    if not isinstance(path, (str, os.PathLike)) or not os.fspath(path).strip():
        return False
    path = os.fspath(path).strip()
    return any(_same_dir(path, folder) for folder in _ytdlp_config_dirs())


def _ytdlp_config_dirs() -> list[str]:
    """Профиль и папки конфига и плагинов yt-dlp («User Configuration» и
    «Installing Plugins» в README yt-dlp)."""
    home = os.path.expanduser("~")
    folders = [home, os.path.join(home, ".yt-dlp"), os.path.join(home, ".yt-dlp", "plugins"),
               os.path.join(home, "yt-dlp-plugins")]
    for root in (os.environ.get("APPDATA", ""),
                 os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")):
        if root:
            folders += [root, os.path.join(root, "yt-dlp"),
                        os.path.join(root, "yt-dlp", "plugins"),
                        os.path.join(root, "yt-dlp-plugins")]
    return folders


def _discard(path: Path) -> None:
    """Удалить файл, если есть (и с атрибутом «только чтение»)."""
    try:
        if path.is_file():
            _make_file_writable(path)
            path.unlink()
    except OSError:
        pass


def _make_file_writable(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    except OSError:
        pass


def _same_dir(a, b) -> bool:
    """Одна ли это папка: сначала по пути, затем — для локальных дисков —
    с раскрытием junction, subst и коротких имён 8.3 (как имя мьютекса
    экземпляра). Сетевые пути не раскрываются: realpath ждал бы тайм-аут SMB
    недоступного сервера на каждом старте (R137)."""
    a, b = os.fspath(a), os.fspath(b)
    if os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b)):
        return True
    if not (_on_local_disk(a) and _on_local_disk(b)):
        return False
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
    except OSError:
        return False


def _on_local_disk(path: str) -> bool:
    """Путь на локальном диске: не UNC и не сетевой диск (без обращения к сети)."""
    if os.name != "nt":
        return True
    drive = os.path.splitdrive(os.path.abspath(path))[0]
    if len(drive) != 2:
        return False                                   # UNC (\\сервер\ресурс)
    try:
        import ctypes
        # DRIVE_REMOVABLE (2), DRIVE_FIXED (3); subst — тип исходного диска.
        return ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") in (2, 3)
    except (OSError, AttributeError):
        return False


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
    # В профиле была своя история без config.json: перед копией портативной
    # она отложена в эту папку (backup/replaced-<время>) — старт сообщает.
    data_replaced_to: Path | None = None
    # Копия данных из этой папки (только для чтения) в профиль не удалась:
    # файлы заняты или нет места — старт сообщает, попытка повторится.
    data_copy_failed: Path | None = None

    # ── Фабрика ───────────────────────────────────────────────────────────────

    @classmethod
    def detect(cls) -> "AppPaths":
        """Выбрать папки: корень — рядом с .exe (flet build) или с исходниками;
        данные — см. _choose_data_dir. Без побочных эффектов, кроме пробы
        записи: копирование в профиль и откладывание конфликта — prepare(),
        после мьютекса экземпляра (main.py), иначе двойной запуск копировал бы
        дважды (R129)."""
        base = cls._flet_build_dir() or Path(__file__).resolve().parent
        return cls(app_dir=base, data_dir=cls._choose_data_dir(base))

    def prepare(self) -> "AppPaths":
        """Подготовить выбранную папку данных и вернуть пути с итогом для
        сообщений старта: копия данных в профиль (портативная стала только для
        чтения), откладывание профиля при конфликте копий, снятие «только
        чтение» с копии (её делали и прежние версии)."""
        base, data, user = self.app_dir, self.data_dir or self.app_dir, self.user_data_dir()
        conflict = None
        if data == base and self._copy_of(user, base) and self._changed_since_copy(user, user):
            # Изменились обе копии: работаем в портативной, данные профиля —
            # в его backup/conflict-<время> (сообщение один раз: профиль больше
            # не копия; станет только для чтения — скопируется заново).
            conflict = self._set_aside(user)
        moved, replaced, failed = (self._copy_data(base, data) if data != base
                                   else (False, None, False))
        copy = data != base and self._copy_of(data, base)
        if copy:
            self._make_writable(data)
        stale = (data != base and not self.dir_writable(base) and copy
                 and self._changed_since_copy(base, data))
        foreign = (data != base and not self.dir_writable(base) and not moved and not failed
                   and (base / "config.json").is_file() and self._mark_of(data) is not None
                   and not copy)
        return replace(self, data_moved_from=base if moved else None,
                       data_stale_from=base if stale else None, data_conflict_with=conflict,
                       data_foreign_from=base if foreign else None,
                       data_replaced_to=replaced, data_copy_failed=base if failed else None)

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
        return bool(source) and _same_dir(source, base)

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
        None — не вышло (базу держит другой процесс): не перенесено ничего,
        метка на месте — сообщение и попытка повторятся при следующем старте."""
        folder = cls._move_aside(copy, cls._ASIDE_ORDER, "conflict")
        if folder is not None:
            try:
                (copy / cls._COPY_MARK).unlink(missing_ok=True)
            except OSError:
                pass
        return folder

    # Порядок откладывания: база первой — её держит другой процесс чаще всего,
    # и тогда не переносится ничего (R136).
    _ASIDE_ORDER = ("savemedia.db", "savemedia.db-wal", "savemedia.db-shm", "cache.json",
                    "config.json")

    @staticmethod
    def _move_aside(root: Path, names, kind: str) -> "Path | None":
        """Перенести файлы names из root в root/backup/<kind>-<время> — все или
        ни одного: сбой возвращает уже перенесённые. None — не вышло."""
        folder = root / "backup" / f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}"
        moved: list[str] = []
        try:
            folder.mkdir(parents=True, exist_ok=True)
            for name in names:
                if (root / name).is_file():
                    os.replace(root / name, folder / name)
                    moved.append(name)
        except OSError:
            AppPaths._restore(folder, root, moved)
            return None
        return folder

    @staticmethod
    def _restore(folder: Path, root: Path, names) -> None:
        """Вернуть отложенные файлы names из folder в root; пустые папки — прочь."""
        for name in reversed(list(names)):
            try:
                os.replace(folder / name, root / name)
            except OSError:
                pass
        for empty in (folder, folder.parent):
            try:
                empty.rmdir()
            except OSError:
                break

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
    # Своя история профиля (без config.json) — не затирается копией (R126).
    _OWN_HISTORY = ("savemedia.db", "savemedia.db-wal", "savemedia.db-shm")

    @classmethod
    def _copy_data(cls, base: Path, target: Path) -> "tuple[bool, Path | None, bool]":
        """Данные лежат в base, писать туда нельзя, а в target их ещё нет —
        скопировать (один раз: дальше config.json уже в target). Исходные не
        удаляем. Без копии пользователь видел бы пустые настройки и историю.
        Своя история target (без config.json: настройки сбросили удалением,
        сессию убили до первого сохранения) не затирается, а откладывается в
        backup/replaced-<время>: не вышло отложить — не копируем; не вышла
        копия — отложенное возвращается. Свой cache.json без истории (версии
        инструментов этой машины) остаётся. → (скопировано, куда отложено,
        не удалось)."""
        if not (base / "config.json").is_file() or (target / "config.json").exists():
            return False, None, False
        import shutil
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False, None, True
        own = [name for name in cls._OWN_HISTORY if (target / name).is_file()]
        if own and (target / "cache.json").is_file():
            own.append("cache.json")
        aside = cls._move_aside(target, own, "replaced") if own else None
        if own and aside is None:
            return False, None, True    # базу профиля держит другой процесс
        mark = target / cls._COPY_MARK
        copied: list[Path] = []
        try:
            mark.write_text(str(base), encoding="utf-8")
            for name in cls._DATA_DIRS:
                if (base / name).is_dir():
                    shutil.copytree(base / name, target / name, dirs_exist_ok=True)
            # Через временное имя (второй одновременный старт не увидит
            # недописанный файл); config.json — последним: он признак «данные
            # уже здесь». Атрибут «только чтение» (CD, ISO, attrib +R) не
            # переносится: иначе не сохранялись бы настройки и история (R135).
            for name in sorted(cls._DATA_FILES, key=lambda n: n == "config.json"):
                if (base / name).is_file() and not (name == "cache.json"
                                                    and (target / name).exists()):
                    temp = target / f"{name}.copying"
                    _discard(temp)
                    shutil.copy2(base / name, temp)
                    _make_file_writable(temp)
                    os.replace(temp, target / name)
                    copied.append(target / name)
            cls._make_writable(target)
        except OSError:
            for path in (*copied, *(target / f"{n}.copying" for n in cls._DATA_FILES), mark):
                _discard(path)
            if aside is not None:
                cls._restore(aside, target, own)
            return False, None, True
        return True, aside, False

    @classmethod
    def _make_writable(cls, folder: Path) -> None:
        """Снять «только чтение» с данных копии (и сделанной 1.7.1–1.9.0)."""
        for name in (*cls._DATA_FILES, "savemedia.db-shm"):
            if (folder / name).is_file():
                _make_file_writable(folder / name)
        for name in cls._DATA_DIRS:
            for root, _dirs, files in os.walk(folder / name):
                for file in files:
                    _make_file_writable(Path(root) / file)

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
        # Своё имя у каждой пробы: общее давало одновременному старту ложное
        # «только для чтения» (R129).
        probe = path / f".write_test-{os.getpid()}-{secrets.token_hex(4)}"
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe.touch()
            probe.unlink()
            return True
        except Exception:
            try:
                probe.unlink(missing_ok=True)   # занят был на миг — не оставлять мусор
            except OSError:
                pass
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
