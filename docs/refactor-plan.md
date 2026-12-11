# План исправлений и рефакторинга SaveMedia (по ревью 2026-12-11)

Источник: ревью кода от 2026-12-11 (4 независимых ревьюера + перепроверка).
Каталог находок — раздел 7; матрица «находка → шаг» — раздел 8;
результаты проверки плана на полноту и непротиворечивость — раздел 9.

Редакция 2 — после независимой проверки (раздел 9).

---

## 1. Принципы, которым должен соответствовать результат

| Принцип | Что это значит в этом проекте | Как проверяем |
|---|---|---|
| **SRP** | У модуля одна причина меняться: экран рисует, контроллер связывает UI с доменом, сервис (`managers/`) делает работу, репозиторий хранит. | Экраны не обращаются к `dm`, `db`, `httpx`, `subprocess` (тест 3.7). |
| **OCP** | Новый провайдер загрузки или инструмент = новый класс + строка в реестре, без правок менеджера, оркестратора, снимка, экранов. | `FakeProvider`/`FakeTool` регистрируются в тестах без изменения ядра. |
| **LSP** | Наследник выполняет контракт базы (например, `final_path()` = «итоговый файл одиночной загрузки или пусто для плейлиста»). | Контрактные тесты, параметризованные всеми провайдерами/инструментами. |
| **ISP** | Экраны зависят от узких фасадов (`DownloadOrchestrator`, `HistoryService`, `ToolsController`, `AppUpdateController`), а не от всего `Services`. | Конструкторы экранов принимают только нужные зависимости. |
| **DIP** | Высокоуровневые модули зависят от абстракций; конкретику подставляет `Services.create` — единственный composition root. | `state.py` и `managers/*` не импортируют конкретные провайдеры/инструменты, кроме реестров. |
| **Abstraction** | Одна абстракция на один реальный шов: ABC с ≥2 реализациями или с тестовым двойником. Без параллельных Protocol + ABC для одного и того же. | Нет Protocol, дублирующих ABC; нет классов-фасадов без поведения. |
| **SoC / слои** | `config` (чистые данные, без ОС-вызовов) ← `state` ← `managers` ← `controllers` ← `screens`. Импорты только «вниз». | Тест импортов и обращений (3.7). |
| **DRY** | Общая инфраструктура в одном месте: процессы, HTTP-клиент с прокси, GitHub-релизы, установка из zip, троттлинг прогресса, общие виджеты. | Нет повторов `create_subprocess_exec … wait_for … kill`, `AsyncClient(proxy=…)`, `_proxy_url`. |
| **YAGNI** | Абстракция или настройка вводится под существующую вариативность, не «на будущее». Значение, которое никто не меняет в UI, — константа. | Каждая новая абстракция в плане имеет ≥2 потребителей или тестовый двойник. |
| **Fail loud** | Каждая граница (сеть, процесс, файл, БД) логирует ошибку; ошибки — типизированные значения/исключения, не магические строки. | Нет `except …: pass` без лога; нет строковых sentinel'ов `"\x00…"`. |

## 2. Правила выполнения

1. **Один шаг — один коммит** (крупный шаг — серия коммитов), тесты зелёные после каждого. Рефакторинг без изменения поведения и исправление поведения — разные коммиты.
2. **Баг — сначала тест**, воспроизводящий его (красный), потом исправление (зелёный).
3. **Перед рефакторингом области — характеризационные тесты** её текущего поведения (шаг 0.4).
4. **Миграции данных** (config.json, SQLite, params в истории) — с резервной копией и тестом на данных старого формата.
5. **Каждая сущность вводится один раз** — в том шаге, где появляется первый потребитель; поздние шаги её только используют (никаких «сделать в фазе 1 и переделать в фазе 3»).
6. Каждая фаза заканчивается релизом через тег (CI собирает и публикует). Перед тегом — ручная smoke-проверка собранного zip (раздел 6).

## 3. Фазы и шаги

### Фаза 0. Страховочная сетка и гигиена (без изменения поведения)

**0.1. Репозиторий** — F4, F34
- `git rm --cached config.json`; в `.gitignore`: `config.json*`, `cache.json`, `update_failed.json`, `*.log.*`, `*.db-wal`, `*.db-shm`.
- **Решение владельца:** личные пути остаются в истории публичного репозитория (3 коммита). Переписывание истории (`git filter-repo` + force push) — разрушительное действие, выполняется только по отдельному решению.
- README: где лежат данные в dev-режиме и в собранной версии.
- `pyproject.toml` → `[tool.flet.app].exclude`: добавить `.flet`, `SaveMedia.png`, `SaveMedia.ico` (проверить, что сборке они не нужны: она берёт `assets/`), убрать дубль `Releases`.

**0.2. Логирование, падения при старте, единый `AppPaths`** — F12, F35, A10 (часть)
- `main.py`: `paths = AppPaths.detect()` **один раз**, затем `configure_logging(paths.log_file)` **до** `ft.run`; `paths` передаётся в `SaveMediaApp` → `Services.create(paths, …)`. `Locale.configure(paths)` — тоже отсюда; убрать повторный `AppPaths.detect()` в `i18n.py:310`.
- `configure_logging`: файловый обработчик на **корневой** логгер; `savemedia.*` — INFO, сторонние — WARNING. Этого достаточно для ошибок фоновых задач: во Flet 0.86.5 `page.run_task` пробрасывает их через done-callback `concurrent.futures` (`flet/controls/page.py:855-874`), и их пишет логгер `concurrent.futures`. (Отдельный `loop.set_exception_handler` не нужен.)
- `SaveMediaApp.main`: тело в `try/except` → лог, `reveal()` окна, диалог с текстом ошибки (иначе процесс без окна из-за `hide_window_on_start`).
- 9 «немых» блоков `except …: pass` в `managers/`, `controllers/`, `screens/`, `config/`: заменить на `log.debug(..., exc_info=True)` либо обосновать комментарием (ожидаемая ситуация).
- Тесты: запись стороннего логгера уровня WARNING и исключение из done-callback `concurrent.futures` попадают в файл.

**0.3. CI** — F26
- `.python-version` = `3.14` (версия, которую упаковывает `flet build`: `build/windows/python314.dll`).
- Кэш uv включён в `setup-uv@v6` по умолчанию. Кэш Flutter SDK **не добавляется**: установка занимает ~1,5 мин (замер по запуску 48816202228), а восстановление кэша такого объёма (десятки тысяч файлов) на Windows-раннере не быстрее. Вернуться, если установка станет узким местом.
- Шаг Release идемпотентен: `gh release view "$TAG" || gh release create …`, затем `gh release upload "$TAG" SaveMedia_win64.zip --clobber`.

**0.4. Характеризационные тесты и вынос `ConfigPersister`** — A13
- Тесты текущего поведения:
  - `ConfigManager`: round-trip полного state; загрузка конфига текущего формата (фикстура — нынешний `config.json` без личных путей).
  - `DownloadManager`: загрузка и раздача на `FakeProvider` (старт, пауза, отмена в очереди, завершение).
  - `ToolsManager.check_all` на `FakeTool` (локальная/удалённая версия, ошибки сети).
  - `Services.create` на `tmp_path` (всё собирается, БД создаётся).
  - `AppPaths.detect` (dev-режим, сборка, нет прав на запись).
- Чистый рефакторинг: debounce/flush записи конфига из `app.py:81-103` → класс `ConfigPersister` (`schedule()`, `flush()`), с тестами. Поведение не меняется; шаг 2.1 только убирает из него `sync_to_state`.

---

### Фаза 1. Критичное: безопасность и потеря данных → релиз 1.1.6

**1.1. Уведомления без инъекции кода** — F1
- **Коммит 1 (исправление):** Windows — скрипт PowerShell становится **константой**, XML передаётся через переменную окружения дочернего процесса: `$x.LoadXml($env:SAVEMEDIA_TOAST_XML)`. macOS — текст передаётся как argv: `osascript -e 'on run argv' -e 'display notification (item 1 of argv) with title (item 2 of argv)' -e 'end run' -- <text> <title>`.
- **Коммит 2 (рефакторинг):** абстракция `Notifier` (ABC `show(text)`) с `WindowsToastNotifier`, `MacNotifier`, `LinuxNotifier` (3 реализации — шов оправдан); выбор по платформе в `Services.create`; `NotificationController` получает `Notifier` (DIP) и решает только «показывать ли».
- Тесты: текст с `’`, `‘`, `'`, `"`, `$()`, `` ` `` не попадает в скрипт; скрипт не зависит от текста.

**1.2. Безопасная загрузка и сохранение конфига** — F2
- Чтение `encoding="utf-8-sig"`.
- Ошибка разбора **или** корректный JSON не-объект → `os.replace(cfg, cfg + ".broken-<timestamp>")`, WARNING в лог; затем дефолты. Файл пользователя никогда не перезаписывается молча.
- Сообщение пользователю: шина синхронная, а подписчик `StatusMessageEvent` (`NavigationController`) создаётся после `Services.create`, поэтому `load()` сохраняет `load_issue`, а `app.py` публикует его после создания контроллеров.
- Запись: `f.flush(); os.fsync(f.fileno())` перед `os.replace`.
- Тесты: BOM читается; битый и не-объектный файлы переименованы, а не перезаписаны; `test_corrupt_file_falls_back_to_defaults` переписать под новое поведение.

**1.3. Жизненный цикл раздачи** — F3, F6
- Новое событие `SeedStoppedEvent(task_id, returncode, error)` вместо `DownloadCompletedEvent(success=True)` при остановке/падении раздачи:
  - репозиторий ставит только `status='completed'` (`_UPDATE_STATUS_ONLY`), `file_path` и `finished_at` не трогает;
  - `HistoryScreen` подписывается на него (иначе запись остаётся «раздаётся» до ручного обновления, `history_screen.py:79-81`);
  - `NotificationController` раздачи не уведомляет; падение раздачи (`returncode ≠ 0`) показывается сообщением в статусе.
- Раздача **не занимает слот**: `_run` берёт `_slot()` только для `not task.seed`.
- Два разных вопроса — два метода `DownloadManager`:
  - `active_count` — ёмкость (только загрузки, без пауз и раздач);
  - `has_running_processes()` — есть ли живые процессы, **включая раздачи** (aria2c держит файлы). Сторож самообновления (`navigation_controller.py:424`) переходит на него.
- Записи, у которых `file_path` уже стёрт старой версией: кнопка «Раздать» неактивна с подсказкой (раздача из папки загрузки могла бы писать в чужой одноимённый файл).
- Тесты: остановка раздачи сохраняет `file_path`; 5 раздач не блокируют загрузку; повторная раздача получает `seed_dir` из сохранённого пути; самообновление блокируется активной раздачей.

**1.4. Прокси: одна нормализация, один клиент** — F5 (+ часть A6)
- Зависимость `httpx[socks]` в `pyproject.toml` + `uv lock`. Шаг CI после Pack проверяет, что `socksio` есть в zip.
- `config/utils.normalize_proxy(raw) -> str` (чистая функция): белый список схем `http`, `https`, `socks5`, `socks5h`; адрес без схемы → `http://`; мусор → `ValueError`.
- Нормализация **на границе состояния**: при загрузке конфига (невалидный сохранённый адрес → прокси выключен + `load_issue`) и при записи из настроек. Пока действует pull-модель, валидация живёт в `SettingsScreen.sync_to_state`; шаг 2.1 переносит её в `bind_field`.
- `AppState.effective_proxy() -> str | None` — единственный источник адреса для всех потребителей: заменяет дубли `_proxy_url` (`tools_controller.py:148`, `navigation_controller.py:359`); его же получают yt-dlp `--proxy`, aria2 `--all-proxy`, winget и `HTTP_PROXY` для `deno upgrade`.
- `managers/infra/http.py`: `get_ok(client, url, **kw)` (= `get` + `raise_for_status`) для всех `fetch_remote_version`. *Выполнение:* `make_client` не вводится — он лишь передавал бы аргументы в `httpx.AsyncClient`, без своего поведения (нарушение принципа «нет фасадов без поведения», раздел 1); прокси уже нормализован на границе состояния, а `DownloadSnapshot.proxy_url` убрал дубли проверки «включён и не пуст» у yt-dlp/aria2c/превью.
- aria2c не поддерживает SOCKS: при включённом `socks*`-прокси оркестратор **отказывает** в запуске aria2c (`SubmitOutcome` с понятной причиной), а не качает напрямую — иначе трафик молча идёт мимо прокси.
- `ToolsController.check_tools`/`_update_tools`: `try/finally` — кнопка всегда возвращается в рабочее состояние, ошибка показывается и логируется.
- Тесты: таблица `normalize_proxy`; загрузка конфига с невалидным прокси; `check_tools` при исключении эмитит конечное состояние; aria2 + socks → отказ.

---

### Фаза 2. Функциональные баги (по пакетам) → релиз 1.2.0

**2.0. Инфраструктурные помощники** (до потребителей) — A6
- `managers/infra/process.py`: `run_process(cmd, *, timeout, env) -> ProcessResult(returncode, output, timed_out)`, `spawn(...)`, `kill_tree(proc)`; на Windows всегда `CREATE_NO_WINDOW`/`startupinfo`. Заменяет три копии в `tools_manager`, запуск в `providers`, `fetch_thumbnail`, `taskkill`.
- `managers/infra/github.py`: `latest_release(client, api_url) -> Release`, `Release.tag`, `Release.asset(name)`; потребители — инструменты yt-dlp/deno/aria2 (2.10) и `app_updater`.
- `managers/infra/archive.py`: `install_members_from_zip(zip_path, dest_dir, members) -> list[str]` — распаковка в staging-папку, проверка «найдены все `members`», затем `os.replace` каждого файла с откатом (`.bak`) при ошибке.
- `ui_utils.ProgressThrottle(step=0.01)` — общий троттлинг прогресса; первым переходит `navigation_controller._on_update_progress`.

**Пакет «Настройки»** — F7, F8, F24, F28, A3
- **2.1. Push-модель настроек.** Поле пишет в `AppState` сразу (`on_change`/`on_blur` через помощник `bind_field(control, get, set, validate)`; валидация прокси переезжает сюда); `ConfigPersister` (из 0.4) откладывает только запись файла. Методы `sync_to_state` экранов удаляются. Привязки указывают на поля `AppState`, форма которого в 3.1 не меняется (из него уходит только кэш, не связанный с UI).
- **2.2. Состояние панели инструментов — один источник.** `ToolsController` хранит UI-модель `ToolsPanelState(mode, busy, message: Msg, progress, rows: dict[binary, RowState(local, remote, status, message: Msg)])`, где `Msg = (key, params, severity)`, и публикует её целиком (`ToolsPanelStateEvent`). Экран только рендерит последнее состояние — при смене языка перерисовываются и кнопка, и строки инструментов. Заменяет склейку `critical:{err}` (`tools_controller.py:128`). Флаг `busy` ставится синхронно в `handle_button_click`. Режим после перезапуска берётся из восстановленного состояния. (Это UI-модель; доменное состояние инструментов — `ToolsStatus` в 3.4, `ToolsPanelState` строится из него.)
- **2.3.** `SettingsScreen.apply_theme` вызывает `refresh_theme_fields()`; три ручных вызова удаляются.

**Пакет «Инструменты»** — F10, F11, F14, F19, F20, F21, F22, F31
- **2.4. Таймауты пакетных менеджеров** — константы `PACKAGE_CHECK_TIMEOUT` (120 с) и `PACKAGE_UPGRADE_TIMEOUT` (900 с) для `_fetch_package_remotes` и `_try_system_upgrade` (в UI их никто не меняет — не настройка).
- **2.5. ffplay.** Удалить `ffplay` из дефолтов; `ToolConfig._merge_binaries` перестаёт добавлять сохранённые бинарники, которых нет в дефолтах (набор бинарников — знание кода). Сохранённые конфиги с `ffplay` чинятся без миграции.
- **2.6. Атомарная установка.** Через `install_members_from_zip`. Перед установкой — `orchestrator.has_running_processes()` (вводится здесь как фасад над `dm.has_running_processes()` из 1.3); при активных — отказ с сообщением.
- **2.7. Состояние после обновления.** После `update_all` повторная проверка выполняется **всегда** (и при частичных ошибках); `managed_overrides` и `tool_versions` фиксируются в `finally`.
- **2.8. Типизированные версии вместо sentinel-строк** — A8. `VersionError(Enum)`: `MISSING`, `CALL_ERROR`, `TIMEOUT`, `NEEDS_RUNTIME`, `REMOTE_ERROR`, `UNKNOWN`; значения версий — `str | VersionError`. `TIMEOUT` не ведёт к переустановке; `remote_is_known` ложен для любой `VersionError`. Сериализация в `VersionState` — явными кодами, с чтением старых `"\x00…"`.
- **2.9. Системная копия перепроверяется** при каждой проверке; если она в порядке и не старее управляемой — override снимается.
- **2.10. `GitHubReleaseTool(BaseTool)`** — общая база yt-dlp/deno/aria2 на `infra/github` и `get_ok`: один запрос релиза за проверку (версия и ассет из одного ответа), `raise_for_status` везде (закрывает F31). Слияние двух URL-настроек в одну — в 3.4 (нужна миграция 3.1).
- **2.11.** Прогресс установки инструментов через `ProgressThrottle`.

**Пакет «Загрузки»** — F9, F13, F15, F30, F33
- **2.12. Кодировка и итоговый путь yt-dlp.** `--encoding utf-8` в команде загрузки **и** в вызове метаданных `fetch_thumbnail`. `final_path()` для плейлиста (`snapshot.playlist_enabled and is_playlist_url(url)`) возвращает `""`; для одиночной загрузки — последнее совпадение, как сейчас (склейка `bv+ba` печатает две строки `Destination` перед `[Merger]`, поэтому считать строки нельзя).
- **2.13. Удаление записи истории** — через `HistoryService.delete_record(task_id)` (вводится здесь, см. 3.3): для активной задачи сначала `cancel`; кнопка скрыта у `running`/`seeding`.
- **2.14.** Временная папка aria2 вычисляется из снимка (`Aria2cProvider.part_dir_for(snapshot)`, детерминирована по URL) — `active_temp_dirs` учитывает и задачи в очереди.
- **2.15.** Метаданные/превью через `infra/process` (убийство дерева, `CREATE_NO_WINDOW`); задача превью отменяется на `AppClosingEvent`.
- **2.16.** Закрытие окна при `orchestrator.has_running_processes()` — диалог подтверждения.

**Пакет «История и БД»** — F18, F32
- **2.17. Миграции SQLite по `PRAGMA user_version`.** Базовая линия: существующие БД имеют `user_version = 0`, но уже все столбцы (`download_repository.py:179-188`) — при `0` и наличии столбцов (`PRAGMA table_info`) ставится `1` без `ALTER`.
- **2.18. Обрезка `meta`.** При сохранении — белый список ключей (`title`, `fulltitle`, `extractor`, `extractor_key`, `_type`, `_is_playlist`); миграция `user_version 2` обрезает существующие записи.
- **2.19. Поиск в истории.** Debounce 300 мс; `HistoryService.search(text, status, limit)` → репозиторий выбирает только нужные столбцы (без `thumbnail`, заголовок через `json_extract(meta,'$.title')`); регистронезависимость для кириллицы сохраняется через `conn.create_function("casefold", 1, str.casefold, deterministic=True)` (SQLite `LIKE` её не даёт, `history_screen.py:47-50`). Превью — по видимым карточкам. *Выполнение:* ленивые превью не сделаны — главная нагрузка (полный JSON yt-dlp в каждой строке, разбор в Python 500 записей) снята обрезкой `meta` и фильтрацией в SQLite; вернуться, если история в сотни записей с превью будет тормозить.

**Пакет «Платформа»** — F16, F17, F23, F27
- **2.20. Один экземпляр.** Именованный mutex `Local\SaveMedia` в `main.py` до `ft.run`; дескриптор хранится в глобальной переменной модуля. Второй экземпляр выводит на передний план окно первого (`FindWindowW` + `SetForegroundWindow`), при неудаче — `MessageBoxW`, затем `os._exit(0)` (в сборке Python живёт внутри `SaveMedia.exe`, окно скрыто — простой `return` оставил бы невидимый процесс).
- **2.21. Окно и несколько мониторов.** Ограничение по виртуальному экрану (`SM_X/Y/CX/CYVIRTUALSCREEN`, 76–79) — в `WindowController.apply_geometry`; ctypes-вызовы уходят из `config/runtime.py` (config — чистые данные). Обновить `test_window_negative_position_clamped`.
- **2.22. Установщик обновления.** Запуск через `[System.Diagnostics.Process]::Start(...)` (без wildcard-разбора `[ ]`); код robocopy ≥ 8 → файл-маркер `update_failed.json` в папке данных; приложение при старте показывает результат и удаляет маркер. `update_failed.json` — в `_KEEP_FILES`.
- **2.23. Папка данных.** Если `config.json` уже есть в одном из кандидатов (рядом с exe / `%LOCALAPPDATA%`) — использовать её, иначе проверка записи; тест `AppPaths.detect`.

**Пакет «Тема и локализация»** — F25, F29
- **2.24.** `ThemeConfig.from_dict(d, defaults)`: светлая палитра и сохранённые темы с `mode=light` (`config/theme.py:88-95`) дополняются `light_default()`.
- **2.25.** `fmt_duration`/`fmt_ts` берут единицы и названия месяцев из `Strings` (новые ключи в `en.json`/`ru.json`).

---

### Фаза 3. Архитектура → релиз 1.3.0

Порядок: 3.1 → 3.2 → 3.3 → 3.4 → 3.5 → 3.6 → 3.7.

**3.1. Персистентность: код владеет дефолтами, кэш отдельно** — A2, A10
- **Кэш** — `tool_versions`, `last_check_time`, `last_needs_update`, `managed_overrides` — уходит из `AppState` в `RuntimeCache` (отдельный объект в `Services`, файл `cache.json`; потеря безвредна). `cache.json` — в `.gitignore` и `_KEEP_FILES`.
- **`config.json` хранит только отличия от дефолтов кода — для всех секций** (`download_path`, `tools`, `tooling`, `timeouts`, тема и т. д.): один общий помощник `dataclass_diff(current, default)` / `dataclass_merge(default, diff)`; валидация остаётся в существующих `from_dict`. Так пользовательские значения, в том числе живущие внутри манифестов (`YtDlpConfig.parameters`: переключатели, `cookies.browser`; URL инструментов из UI настроек), сохраняются как переопределения, а непереопределённые значения обновляются вместе с релизом.
- **Схема** `"schema": 2`. Миграция v1 → v2:
  - резервная копия `config.json.v1.bak`;
  - значения, равные **текущим или известным прошлым** дефолтам (`LEGACY_DEFAULTS`, в т. ч. `_LEGACY_YT_DLP_ARGS`, прежние URL), отбрасываются; остальные остаются переопределениями;
  - кэш переносится в `cache.json`.
- **Откат на старую версию:** сборка ≤ 1.2 читает схему 2 как частичный конфиг и берёт дефолты для отсутствующего; полные значения — в `config.json.v1.bak`. Указать в заметках к релизу.
- `state.py` не импортирует `managers.tool_registry`: дефолты инструментов передаются в `ConfigManager` из реестра в `Services.create` (DIP).
- README (раздел о переопределениях в config.json, строка ~60) — обновить.

**3.2. Провайдеры загрузки: настоящий OCP** — A5, A11 (часть)
- Одна абстракция: `DownloadProvider(ABC)` ← `SubprocessProvider` ← `YtDlpProvider`, `Aria2cProvider`. Удалить дублирующий `Protocol` и `provider_factories`/`DEFAULT_PROVIDER`.
- `ProviderRegistry` (внедряется в `DownloadManager`, оркестратор, контроллер буфера обмена): `create(key)`, `resolve_for_url(url)`, `extract_urls(text)`, `default`.
- Знание об инструменте — в провайдер (методы базы с безопасными значениями по умолчанию): `supports_metadata()` (сейчас `thumbnails.supports()` захардкожен), `should_log_line(line)` (сейчас троттлинг `"[#"` в `DownloadManager`), `temp_dir_for(snapshot)`, `clean_temp(...)`, `display_name(url)` (сейчас `torrent_name` в оркестраторе), `claims_url`, `is_valid_url`, `describe(snapshot) -> tags/folder` (для истории).
- `DownloadSnapshot` = общие поля + `options` (frozen-dataclass опций провайдера). Params в истории получают версию (`"v": 2`); `from_params` читает оба формата.
- **Все чтения params вне снимка** уходят через `from_params`/провайдера: теги (`history_screen.py:280-284`), папка (`:309-310`), ветка `rec.source == "aria2c"` (`:298`). Тест: записи старого и нового формата отображаются и возобновляются одинаково.
- Контрактный тест, параметризованный всеми провайдерами + `FakeProvider`.
- *Выполнение:* `should_log_line` реализован как `is_readout(line)` — провайдер лишь распознаёт строку-сводку, а политика «раз в N секунд при раздаче» остаётся у менеджера (она общая для всех провайдеров); `describe` — методы снимка `tags()`/`result_folder(extractor)` поверх опций провайдера; `supports_metadata` — флаг `SUPPORTS_METADATA` рядом с `SUPPORTS_PAUSE`.

**3.3. Сценарии загрузок и истории — только через фасады** — A1, A4 (часть)
- `DownloadOrchestrator` (фасад загрузок для экранов): `submit…`, `cancel`, `pause`, `resume`, `is_paused`, `capacity()` (занято/лимит), `has_running_processes()` (из 2.6), `seed(record)`, `stop_seed(task_id)`. Главный экран и история больше не обращаются к `dm` (сейчас `main_screen.py:647,715-748`, `history_screen.py:498,503`); `None` из `dm.add` → сообщение «нет aria2c»; дубль `from_params` + `replace` в истории удаляется.
- `HistoryService` (фасад истории, вводится в 2.13): `get_history`, `search`, `stats`, `purge_older_than`, `delete_record` — экраны истории и настроек больше не обращаются к `db` (сейчас `history_screen.py:208,472,508`, `settings_screen.py:348`).
- `DownloadRecord` переносится из `download_repository` в модуль моделей `managers/models.py`, чтобы экраны не импортировали репозиторий.
- Снятие задачи на паузе из `dm` по таймауту — политика оркестратора (сейчас таймер карточки, `main_screen.py:730-735`); экран только убирает карточку по событию.

**3.4. Инструменты: одно состояние, меньше церемоний** — A9, A12, A11 (часть)
- `ToolsManager` — единственный владелец доменного `ToolsStatus` (локации, версии, `needs_update`, overrides); `RuntimeCache` его сохраняет, `ToolsController` строит из него `ToolsPanelState` (2.2).
- Удалить `ToolSpec` Protocol (дубль `BaseTool`); объединить `ToolBinary`/`BinaryDef`; убрать повторную реализацию `primary_binary` в менеджере.
- deno/aria2: две настройки URL (`version_url == download_url`) сливаются в одну `release_url`; миграция в рамках схемы 2 (3.1): если пользователь менял одну из двух — берётся изменённая; в UI настроек — одно поле.
- Пакетные менеджеры: один класс `ManifestPackageManagerAdapter`; удалить `PackageManagerAdapter` Protocol и фасады `WingetAdapter`/`UvToolAdapter` (тесты — на манифестах). Детекторы/парсеры остаются данными кода; по 3.1 в конфиг попадают только изменённые.
- `chunk_size` — одна константа, не настройка.
- *Выполнение:* строки панели `ToolsController` строит из `ToolsStatus.versions` — колбэк движка `on_remote_done(binary)` лишь сообщает, что бинарник готов (живое обновление строк во время проверки сохранено); из того же `ToolsStatus` заполняется `RuntimeCache`.

**3.5. Тонкие экраны** — A4, A7, A6 (UI)
- `AppUpdateController` (проверка, скачивание, установка, прогресс) выносится из `NavigationController`; диалог About только рендерит его состояние.
- `settings_screen.py` → `screens/settings/`: `general_section.py`, `theme_editor.py`, `tools_panel.py`, `screen.py` (композиция).
- `main_screen.py`: карточка загрузки → `screens/widgets/download_card.py`.
- `screens/widgets/common.py`: `surface_card(...)` (стиль ~10 повторов), `thumbnail_image(bytes)` (2 повтора), переключатели режимов на `ft.SegmentedButton`.
- Экраны получают узкие зависимости (ISP), а не весь `Services`.
- *Выполнение:* разделы настроек — классы с регистрацией виджетов в экране (как `ColorRow`), а не наследники `ThemeTarget`: тема и язык остаются одним механизмом на экран. Переключатели режимов **не** переведены на `ft.SegmentedButton`: это меняет внешний вид, а текущие кнопки уже строятся из палитры темы; вернуться, если понадобится единый стиль переключателей. `tool_binaries` для панели инструментов передаёт `app.py` (экран не импортирует реестр инструментов).

**3.6. Мёртвый код** — A11
- Удалить: `ConfigManager.load_window_geometry`, `DownloadManager.cancel_all`/`can_pause`, `DownloadRepository.get_by_url`, недостижимый `TypeError`-fallback в `_on_started`, обёртки `_provider_source`/`_write_log`, ветки PyInstaller в `paths.py` и dev-зависимости `pyinstaller`/`pillow`, `dispose`/`_unsubs` экранов (если после 3.5 нет вызывающих).
- Поле `source` удалить **только** из событий Progress, Postprocessing, Completed, Cancelled, Paused, Resumed, Seeding. В `DownloadStartedEvent` (пишется в `downloads.source`, `download_repository.py:247`) и `ResumeDownloadEvent` (`download_orchestrator.py:185`) оно используется.
- Перед удалением — `grep` по проекту и тестам.
- *Выполнение:* `load_window_geometry` уже отсутствовал. `dispose`/`_unsubs` экранов оставлены: их вызывает подписка на `AppClosingEvent` — экраны перестают обновлять закрывающееся окно (условие «если нет вызывающих» не выполнено).

**3.7. Защита архитектуры тестами**
- Тест на `ast`:
  - импорты: `config` не импортирует `state/managers/controllers/screens` и `ctypes`; `managers` не импортирует `flet`, `controllers`, `screens`; `screens` не импортирует `managers.download_manager`, `managers.download_repository`, `httpx`, `subprocess`;
  - обращения: в `screens/` нет атрибутов `_dm`, `_db`, `svc.dm`, `svc.db`.

---

## 4. Зависимости между шагами

```
0.x ─► 1.x ─► 2.0 ─► 2.1…2.25 ─► 3.1 ─► 3.2 ─► 3.3 ─► 3.4 ─► 3.5 ─► 3.6 ─► 3.7

0.2 (единый AppPaths)          ─► 3.1
0.4 (ConfigPersister)          ─► 2.1
1.3 (SeedStoppedEvent,
     has_running_processes)     ─► 2.6, 2.16, 3.3
1.4 (normalize_proxy,
     effective_proxy, infra/http) ─► 2.1, 2.10, 3.4
2.0 (process)                  ─► 2.4, 2.9, 2.15, 2.22
2.0 (github)                   ─► 2.10
2.0 (archive)                  ─► 2.6
2.0 (ProgressThrottle)         ─► 2.11
2.2 (ToolsPanelState)          ─► 3.4, 3.5
2.6 (orchestrator.has_running_processes) ─► 2.16, 3.3
2.13 (HistoryService)          ─► 2.19, 3.3
2.17 (user_version)            ─► 2.18 ─► 2.19
2.21 (ctypes из config)        ─► 3.7
3.1 (RuntimeCache, schema 2)   ─► 3.4
3.2 (DownloadRecord/params)    ─► 3.3
```

## 5. Риски

| Риск | Мера |
|---|---|
| Миграция конфига v1→v2 теряет пользовательские правки | Резервная копия, `LEGACY_DEFAULTS`, тест на реальном конфиге старого формата. |
| Откат на старую сборку после миграции | Старая сборка берёт дефолты для отсутствующего; полный конфиг — в `config.json.v1.bak`; заметка в релизе. |
| Старые записи истории (плоские params) не возобновляются или не отображаются после 3.2 | Версия params, `from_params` и `describe` читают оба формата; тест. |
| `socksio` не попадает в сборку `flet build` | Шаг CI проверяет содержимое zip (1.4). |
| Windows-специфичное (mutex, тосты, установщик) не покрыто CI-тестами | Юнит-тесты на построение команд/скриптов + ручной smoke (раздел 6). |
| Push-модель настроек вызывает запись на каждый символ | Запись файла остаётся под debounce (`ConfigPersister`); в state — сразу. |
| Личные пути в истории git | Решение владельца (0.1); без него история не переписывается. |

## 6. Ручной smoke перед каждым релизом

1. Установка из zip в путь с кириллицей, пробелом и `[ ]`; первый запуск; окно появляется.
2. Загрузка одиночного YouTube-видео (склейка `bv+ba`) с `｜` и эмодзи в названии → «Открыть файл» работает.
3. Торрент: скачать → раздать → остановить → раздать снова (путь не теряется, слоты свободны, история обновилась сама).
4. Включить прокси `socks5://…` → проверка инструментов не зависает; aria2c-загрузка отклоняется с причиной.
5. Сменить язык при «есть обновления» → кнопка и строки инструментов переведены, действие совпадает с надписью.
6. Закрыть окно во время загрузки → подтверждение; после перезапуска — «незавершённая».
7. Второй запуск при открытом приложении → поднимается окно первого, второй процесс не остаётся.
8. Самообновление из About; при активной раздаче — отказ.
9. Испорченный `config.json` (BOM, обрезанный) → приложение стартует, файл сохранён как `.broken-…`, пользователь видит сообщение.

## 7. Каталог находок

Обозначения: **К** — критично, **В** — высокий, **С** — средний, **Н** — низкий, **А** — архитектура.

| ID | Ур. | Находка | Где |
|---|---|---|---|
| F1 | К | Инъекция кода в PowerShell-скрипт тоста через кавычки `‘’` в названии; то же для `osascript` | `controllers/notification_controller.py:90,195` |
| F2 | К | Битый config.json (BOM, обрыв записи, JSON не-объект) молча заменяется дефолтами и перезаписывается; нет fsync | `managers/config_manager.py:199,209-218`; `app.py:139` |
| F3 | К | Остановка раздачи стирает `file_path`/`finished_at`; следующая раздача ищет не там; тост «загрузка завершена»; падение раздачи выдаётся за успех | `managers/download_manager.py:323-343`; `managers/download_repository.py:255` |
| F4 | В | `config.json` с личными путями в git; в `.gitignore` нет логов ротации, `-wal/-shm`, `.tmp` | `config.json`, `.gitignore` |
| F5 | В | SOCKS-прокси по умолчанию без `socksio`, адрес без схемы → исключение; `check_tools` без try → кнопка зависает; проверка обновлений/превью молча падают; aria2 не умеет SOCKS | `config/constants.py:32`; `controllers/tools_controller.py:66`; `managers/tools_manager.py:154,322` |
| F6 | В | Раздачи занимают слоты навсегда; отмена раздачи в очереди → статус `cancelled` | `managers/download_manager.py:144,256` |
| F7 | С | Правки в настройках попадают в state только через debounce — действия используют старые значения | `app.py:81`; `screens/settings_screen.py:764`; `controllers/navigation_controller.py:256` |
| F8 | С | Смена языка сбрасывает текст кнопки в «Проверить» при режиме «обновить»; строки статуса инструментов не переводятся | `screens/settings_screen.py:606-624` |
| F9 | С | yt-dlp без `--encoding utf-8` (загрузка и метаданные) теряет символы пути на cp1251; `final_path` у плейлиста = последний файл | `managers/providers.py:320-350,412-418` |
| F10 | С | `winget upgrade`/`deno upgrade` ограничены сетевым таймаутом 30 с как общим | `managers/tools_manager.py:347,407` |
| F11 | С | Отсутствие неиспользуемого ffplay даёт вечное «есть обновления» и ставит свою копию ffmpeg | `managers/tool_registry.py:216` |
| F12 | С | Лог пишет только логгер `savemedia`; падение при старте → невидимый процесс без записи в лог | `app_logging.py:32`; `app.py:52` |
| F13 | С | Удаление записи истории у идущей раздачи/загрузки без остановки процесса | `screens/history_screen.py:330,471` |
| F14 | С | Прогресс установки инструментов: `page.update()` на каждые 16 КБ | `managers/tool_specs.py:314`; `screens/settings_screen.py:705` |
| F15 | С | «Очистить временные папки» удаляет `.part` задачи в очереди | `managers/download_manager.py:158`; `managers/providers.py:556` |
| F16 | С | Нет защиты от второго экземпляра (статусы загрузок, самообновление, конфиг) | `main.py`; `managers/download_repository.py:116`; `managers/app_updater.py:131` |
| F17 | С | Позиция окна ограничена основным монитором | `config/runtime.py:24-66` |
| F18 | С | Поиск в истории на каждую клавишу: `SELECT *` 500 строк с полным JSON yt-dlp и BLOB превью на UI-цикле | `screens/history_screen.py:205`; `managers/thumbnails.py:66` |
| F19 | С | Инструменты заменяются на месте: нет проверки активных процессов и полноты архива, возможен «смешанный» комплект | `managers/tool_specs.py:338`; `managers/tool_registry.py:251` |
| F20 | С | При частичной ошибке обновления `managed_overrides`/`tool_versions` не сохраняются | `controllers/tools_controller.py:104,143` |
| F21 | С | Таймаут пробы версии = ошибка вызова → переустановка; `remote_is_known` принимает sentinel | `managers/tools_manager.py:239`; `managers/tool_specs.py:85,98` |
| F22 | Н | После выбора управляемой копии системная больше не перепроверяется | `managers/tool_resolver.py:89`; `managers/tools_manager.py:181` |
| F23 | Н | Установщик: `Start-Process` ломается на `[ ]` в пути; коды robocopy ≥ 8 игнорируются | `managers/app_updater.py:148` |
| F24 | Н | Обновление инструментов без защиты от повторного входа; режим кнопки после перезапуска расходится с контроллером | `controllers/tools_controller.py:57`; `screens/settings_screen.py:649` |
| F25 | Н | Недостающие цвета светлой темы (и сохранённых светлых тем) заполняются тёмными | `config/theme.py:53-60,88-95` |
| F26 | Н | CI: нет `.python-version`, нет кэша Flutter, `gh release create` не идемпотентен | `.github/workflows/build-windows.yml` |
| F27 | Н | Папка данных выбирается пробой записи при каждом запуске | `paths.py:51` |
| F28 | Н | Переключение тёмная/светлая не обновляет поля редактора цветов | `controllers/navigation_controller.py:168`; `screens/settings_screen.py:147` |
| F29 | Н | `fmt_duration`/`fmt_ts` с захардкоженной локалью | `ui_utils.py:52` |
| F30 | Н | `taskkill` без `CREATE_NO_WINDOW`; процесс превью не убивается деревом и не отменяется на выходе | `managers/providers.py:189,416` |
| F31 | Н | `Aria2cTool.install` без `raise_for_status` | `managers/tool_registry.py:328` |
| F32 | Н | Миграции SQLite повторяют `ALTER` на каждом старте | `managers/download_repository.py:179-194` |
| F33 | Н | Закрытие окна убивает загрузки без подтверждения | `controllers/window_controller.py` |
| F34 | Н | `exclude` сборки: нет `.flet` и иконок README, дубль `Releases` | `pyproject.toml` |
| F35 | Н | 9 «немых» `except …: pass` без лога | `managers/`, `controllers/`, `screens/`, `config/` |
| A1 | А | Раздача встроена в путь загрузки (события, слоты, ветки отмены) | `download_manager`, `history_screen` |
| A2 | А | `AppState` смешивает настройки и кэш; сохраняется целиком → дефолты замораживаются у пользователей | `state.py`, `config_manager.py:184`, `config/tools.py:418` |
| A3 | А | «Виджеты как буфер правки» (pull-модель) | `app.py:69-99` |
| A4 | А | Бизнес-логика и прямой доступ к `dm`/`db` в экранах; самообновление в навигации; снятие паузы таймером карточки | `history_screen.py:208,472,487-508`, `main_screen.py:647,715-748`, `settings_screen.py:348`, `navigation_controller.py:359` |
| A5 | А | Подключаемость на словах: Protocol дублирует базовый класс, знание о yt-dlp/aria2 размазано по snapshot/менеджеру/оркестратору/буферу/истории | `providers.py:72,746`, `snapshot.py`, `thumbnails.py:44`, `download_manager.py:287`, `download_orchestrator.py:196`, `history_screen.py:280-310` |
| A6 | А | Дублирование: процессы ×3, `AsyncClient(proxy)` ×5, `_proxy_url` ×2, zip ×3, GitHub ×2, data-URI ×2, стиль карточки ×10, группы переключателей | разные |
| A7 | А | Крупные файлы: `settings_screen` 874, `providers` 872, `main_screen` 756 строк | — |
| A8 | А | Неровная обработка ошибок; версии-sentinel'ы в одном пространстве со строками версий | `tools_manager.check_all`, `tool_specs.py:39` |
| A9 | А | Состояние инструментов в 4 местах (overrides, `_needs_update`, режим кнопки, сохранённые копии) | `tools_manager`, `tools_controller`, `state` |
| A10 | А | Инверсия слоёв `state.py → managers.tool_registry`; `AppPaths.detect()` в нескольких местах | `state.py:19`, `main.py:9`, `i18n.py:310` |
| A11 | А | Мёртвый код и лишние фасады | см. 3.4, 3.6 |
| A12 | А | Deno/aria2: `version_url == download_url` → два запроса и две настройки | `tool_registry.py` |
| A13 | А | Пробелы в тестах: `Services.create`, `AppPaths.detect`, логирование, debounce/flush, битый конфиг | `tests/` |

## 8. Матрица «находка → шаг»

| Находка | Шаги | | Находка | Шаги |
|---|---|---|---|---|
| F1 | 1.1 | | F25 | 2.24 |
| F2 | 1.2 | | F26 | 0.3 |
| F3 | 1.3 | | F27 | 2.23 |
| F4 | 0.1 | | F28 | 2.3 |
| F5 | 1.4 | | F29 | 2.25 |
| F6 | 1.3 | | F30 | 2.0, 2.15 |
| F7 | 2.1 | | F31 | 2.10 |
| F8 | 2.2 | | F32 | 2.17 |
| F9 | 2.12 | | F33 | 2.16 |
| F10 | 2.0, 2.4 | | F34 | 0.1 |
| F11 | 2.5 | | F35 | 0.2 |
| F12 | 0.2 | | A1 | 1.3, 3.3 |
| F13 | 2.13 | | A2 | 3.1 |
| F14 | 2.0, 2.11 | | A3 | 0.4, 2.1 |
| F15 | 2.14 | | A4 | 2.13, 3.3, 3.5, 3.7 |
| F16 | 2.20 | | A5 | 3.2 |
| F17 | 2.21 | | A6 | 1.4, 2.0, 2.10, 3.5 |
| F18 | 2.18, 2.19 | | A7 | 3.5 |
| F19 | 2.0, 2.6 | | A8 | 0.2, 1.4, 2.8 |
| F20 | 2.7 | | A9 | 2.2, 3.4 |
| F21 | 2.8 | | A10 | 0.2, 3.1, 3.7 |
| F22 | 2.9 | | A11 | 3.2, 3.4, 3.6 |
| F23 | 2.22 | | A12 | 2.10, 3.4 |
| F24 | 2.2 | | A13 | 0.4 |

## 9. Проверка плана на полноту и непротиворечивость

Проверяли: автор (внутренние ссылки, граф, слои) и независимый ревьюер, не видевший рассуждений автора, — по реальному коду. Все находки каталога (34 F + 13 A) были в матрице, ссылки на код подтверждены выборочно. Найдено и исправлено в редакции 2:

| # | Тип | Что было не так (редакция 1) | Исправление |
|---|---|---|---|
| 1 | Ошибочное допущение | 2.12: «несколько `Destination` → пустой путь» сломал бы «Открыть файл» у любого видео со склейкой `bv+ba` | Плейлист определяется по снимку; `--encoding utf-8` и для вызова метаданных |
| 2 | Пробел | 1.3: история не обновлялась бы по новому событию; `active_count` нужен и сторожу самообновления; падение раздачи выдавалось за успех; записи со стёртым путём оставались опасными | Подписка истории; `active_count` vs `has_running_processes()`; код возврата в событии; «Раздать» неактивна без пути |
| 3 | Ошибочное допущение / пробел | 1.4: `make_client(state)` (инфраструктура зависела от `AppState`); 4 места вместо 5; валидация только в UI, без сохранённых значений и не-httpx потребителей; aria2 + SOCKS молча шёл мимо прокси | `make_client(proxy)`; нормализация на границе состояния; `effective_proxy()`; отказ aria2 при SOCKS |
| 4 | Ошибочное допущение | 1.2: `StatusMessageEvent` из `load()` терялся (подписчик создаётся позже); JSON не-объект не считался битым | `load_issue` публикуется из `app.py`; не-объект = битый |
| 5 | Ошибочное допущение | 0.2: `loop.set_exception_handler` не ловит ошибки `page.run_task` во Flet 0.86.5; логирование настраивалось после `AppPaths.detect`/`Locale` | Корневой обработчик + тест; логирование и `AppPaths` — в `main.py` до `ft.run` |
| 6 | Пробел / миграция | 3.1: пользовательские значения внутри манифестов (параметры yt-dlp, URL из UI) не были учтены; `timeouts` оставались замороженными; не было политики отката | Diff-персистентность для всех секций; `LEGACY_DEFAULTS`; политика отката; `cache.json` в `.gitignore`/`_KEEP_FILES` |
| 7 | Пробел | 3.2: params читаются в истории мимо `from_params` | Все чтения через `from_params`/`describe`; тест обоих форматов |
| 8 | Противоречие | §1 SRP/3.7 против 3.3: экраны оставались бы с прямыми вызовами `dm`/`db`; `has_active_downloads` вводился в 3.3, а нужен в 2.6/2.16 | Фасады расширены (`DownloadOrchestrator`, `HistoryService`), `DownloadRecord` в модели; 3.7 проверяет и обращения; метод вводится в 1.3/2.6 |
| 9 | Противоречие | `ConfigPersister` выносился и в 0.4, и в 2.1; ссылка «см. 2.2» | Выносится один раз в 0.4 |
| 10 | Пробел | 2.2: строки статуса инструментов не входили в `ToolsPanelState` → F8 исправлялся наполовину | В модель добавлены строки и параметризованные сообщения |
| 11 | Осуществимость | 2.20: выход второго экземпляра без окна оставлял невидимый процесс | Активировать окно первого / `MessageBoxW`, затем `os._exit(0)` |
| 12 | Противоречие | 2.21 расширял ctypes-вызовы в `config` вопреки «config — чистые данные» | Ограничение окна — в `WindowController` |
| 13 | Пробел / порядок | 2.17–2.19: поиск терял регистронезависимость для кириллицы; не было базовой линии `user_version`; поиск зависел от обрезки `meta` без ребра в графе | `casefold` в SQLite, базовая линия, порядок 2.17 → 2.18 → 2.19 |
| 14 | Переусложнение | `BinaryDef.required` (один потребитель); сохраняемые таймауты вопреки «константа, не настройка»; 2.10 переделывался в 3.4; рефакторинг `Notifier` в одном коммите с исправлением безопасности | ffplay удаляется из кода; таймауты — константы; `GitHubReleaseTool` вводится в 2.10; 1.1 — два коммита |
| 15 | Ошибочное описание | 3.6: поле `source` используется в `DownloadStartedEvent`/`ResumeDownloadEvent` | Удаляется только из остальных событий |
| 16 | Мелкие пробелы | Личные пути в истории git; проверка `socksio` обещана, но не запланирована; «немые» `except: pass`; светлые сохранённые темы; README | Решение владельца в 0.1; шаг CI в 1.4; F35 → 0.2; 2.24; README в 3.1 |

**Итог проверки:**
- *Полнота:* каждая находка имеет шаг, который устраняет корневую причину. Сохранённые данные (config.json, `cache.json`, SQLite, params в истории) получают миграцию с резервной копией и тестом старого формата.
- *Непротиворечивость:* каждая сущность вводится один раз, в шаге первого потребителя. Граф (раздел 4) содержит все рёбра «ввод → использование». Шаги не нарушают принципы раздела 1: слои, фасады для экранов, одна абстракция на шов, константы вместо ненужных настроек.

**Открытые решения владельца:**
1. Переписывать ли историю git, чтобы убрать личные пути (0.1).
2. Согласие на схему конфига 2 с политикой отката (3.1).
