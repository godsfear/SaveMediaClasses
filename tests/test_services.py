"""Services.create: композиционный корень собирается на пустой папке данных."""

from events import EventBus
from managers.download_orchestrator import DownloadOrchestrator
from paths import AppPaths
from services import Services
from state import AppState


def test_create_wires_everything_on_empty_data_dir(tmp_path):
    paths = AppPaths(app_dir=tmp_path)

    svc = Services.create(paths, safe_update=lambda: None,
                          task_runner=lambda *_a, **_k: None)

    assert svc.paths is paths
    assert isinstance(svc.bus, EventBus)
    assert isinstance(svc.state, AppState)
    assert isinstance(svc.downloads, DownloadOrchestrator)
    assert paths.tools_dir.is_dir()
    assert paths.db_file.is_file()
    assert svc.db.get_history(limit=1) == []
    assert not paths.config_file.exists()     # конфиг пишется только при сохранении
