import flet as ft

from app import SaveMediaApp
from app_logging import configure_logging
from i18n import Locale
from paths import AppPaths

# Настройка процесса — до Flet: пути определяются один раз, лог пишется с самого
# начала (иначе падение при старте не оставило бы следов).
paths = AppPaths.detect()
configure_logging(paths.log_file)
Locale.configure(paths)

# `flet run` исполняет файл как __main__, а production bundle импортирует модуль
# `main`. Поэтому запуск нельзя прятать за `if __name__ == "__main__"`: в сборке
# Flutter-окно откроется, но Python-приложение не подключится и останется пустым.
ft.run(SaveMediaApp(paths).main, assets_dir=str(paths.assets_dir))
