import os

import flet as ft

import single_instance
from app import SaveMediaApp
from app_logging import configure_logging
from i18n import Locale
from managers.app_updater import mark_update_ready
from paths import AppPaths

# После самообновления установщик прежней версии ждёт отметки «новая версия
# стартовала» и без неё откатывает обновление (managers/install.ps1). Отметка —
# сразу после импортов (сломанный модуль новой версии — откат) и до окна:
# холодный старт под антивирусом бывает долгим, а ждут её до 120 с. Вторая —
# «готова» (<отметка>.ready) — после показа окна (SaveMediaApp). Имя
# переменной — контракт (managers.app_updater.UPDATE_ACK_ENV).
_update_ack = os.environ.pop("SAVEMEDIA_UPDATE_ACK", "")
if _update_ack:
    try:
        with open(_update_ack, "w", encoding="utf-8") as _f:
            _f.write("started")
    except OSError:
        pass   # установщик откатит обновление — это лучше, чем не запуститься
# Установщик (powershell -ExecutionPolicy Bypass) оставляет политику в окружении —
# ни приложению, ни его дочерним процессам она не нужна.
os.environ.pop("PSExecutionPolicyPreference", None)

# Настройка процесса — до Flet: пути выбираются один раз (без побочных
# эффектов), переводы нужны и ветке второго экземпляра ниже.
paths = AppPaths.detect()
Locale.configure(paths)
# Поиск exe без текущей папки — и для нас (shutil.which), и для дочерних
# процессов: ffmpeg.exe, оказавшийся в рабочей папке, не подменит системный.
os.environ.setdefault("NoDefaultCurrentDirectoryInExePath", "1")

# Второй экземпляр (той же папки данных) — поднять окно первого и выйти. os._exit, а не return:
# в сборке Python живёт внутри SaveMedia.exe с изначально скрытым окном —
# без явного выхода остался бы невидимый процесс. Проверка — ДО подготовки
# папки данных: двойной запуск иначе копировал бы данные в профиль дважды (R129).
if not single_instance.acquire(single_instance.mutex_name(paths.data_dir)):
    # Второй экземпляр после обновления — не сбой новой версии: «готова»,
    # иначе установщик откатил бы её.
    mark_update_ready(_update_ack)
    if not single_instance.activate_existing():
        # Язык — из config.json (выбранный пользователем, а не язык ОС).
        from managers.config_manager import ConfigManager
        single_instance.show_message(
            Locale.load(ConfigManager.language_of(paths.config_file)).already_running)
    os._exit(0)

# Папка данных — копия в профиль, откладывание конфликта; лог — с этого
# момента (падение при старте оставит следы).
paths = paths.prepare()
configure_logging(paths.log_file)

# `flet run` исполняет файл как __main__, а production bundle импортирует модуль
# `main`. Поэтому запуск нельзя прятать за `if __name__ == "__main__"`: в сборке
# Flutter-окно откроется, но Python-приложение не подключится и останется пустым.
ft.run(SaveMediaApp(paths, update_ack=_update_ack).main, assets_dir=str(paths.assets_dir))
