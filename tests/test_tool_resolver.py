"""Политика выбора системных и управляемых внешних инструментов."""

import os
from types import SimpleNamespace

import pytest

import managers.tool_resolver as resolver_module
from config import InstallationDetector
from managers.tool_resolver import ToolOrigin, ToolResolver


def _paths(tmp_path):
    tools = tmp_path / "tools"
    app = tmp_path / "app"
    tools.mkdir()
    app.mkdir()
    return SimpleNamespace(tools_dir=tools, app_dir=app)


def test_system_binary_has_priority_over_managed(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    managed = paths.tools_dir / ("deno.exe" if os.name == "nt" else "deno")
    managed.write_bytes(b"managed")
    system = str(tmp_path / "system" / managed.name)
    monkeypatch.setenv("PATH", str(tmp_path / "system"))
    monkeypatch.setattr(resolver_module, "find_executable",
                        lambda name, folders: system if name == "deno" else "")

    location = ToolResolver(paths).resolve("deno")

    assert location.origin == ToolOrigin.SYSTEM
    assert location.path == system


def test_managed_binary_is_fallback_and_can_be_explicitly_preferred(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    filename = "yt-dlp.exe" if os.name == "nt" else "yt-dlp"
    managed = paths.tools_dir / filename
    managed.write_bytes(b"managed")
    system = str(tmp_path / "system" / filename)
    monkeypatch.setattr(resolver_module, "find_executable", lambda *a: system)
    resolver = ToolResolver(paths)

    assert resolver.resolve("yt-dlp").origin == ToolOrigin.SYSTEM
    resolver.prefer_managed("yt-dlp")
    assert resolver.resolve("yt-dlp") == resolver.managed("yt-dlp")


def test_child_path_keeps_system_before_managed(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    system_dir = str(tmp_path / "system")
    monkeypatch.setenv("PATH", system_dir)

    entries = ToolResolver(paths).process_env()["PATH"].split(os.pathsep)

    assert entries[0] == system_dir
    assert entries.index(str(paths.tools_dir)) > 0
    # Папка программы — не в PATH детей: осталась от первой версии (инструменты
    # в корне), а exe, оказавшийся там, перехватывал бы запуски (план 5, 12.4).
    assert str(paths.app_dir) not in entries


def test_child_env_does_not_leak_embedded_python_runtime(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "embedded-python"))
    monkeypatch.setenv("PythonPath", str(tmp_path / "embedded-packages"))
    monkeypatch.setenv("PYTHONNOUSERSITE", "1")
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / ".venv"))

    env = ToolResolver(paths).process_env()
    keys = {name.casefold() for name in env}

    assert "pythonhome" not in keys
    assert "pythonpath" not in keys
    assert "pythonnousersite" not in keys
    assert "virtual_env" not in keys


@pytest.mark.parametrize("package_id,binary,subdir", [
    ("DenoLand.Deno", "deno.exe", ""),
    ("Gyan.FFmpeg", "ffmpeg.exe", ""),
    # Реальная раскладка Gyan.FFmpeg: бинарник во вложенной bin пакета.
    ("Gyan.FFmpeg", "ffmpeg.exe", r"ffmpeg-8.0-full_build\bin"),
    ("BtbN.FFmpeg.GPL.8.1", "ffmpeg.exe", ""),
    ("yt-dlp.FFmpeg", "ffprobe.exe", ""),
])
def test_winget_link_is_identified_as_package_managed(
    tmp_path, monkeypatch, package_id, binary, subdir,
):
    paths = _paths(tmp_path)
    link = rf"C:\Users\tester\AppData\Local\Microsoft\WinGet\Links\{binary}"
    packages = r"C:\Users\tester\AppData\Local\Microsoft\WinGet\Packages"
    target = (packages + "\\" + package_id + "_Microsoft.Winget.Source_8wekyb3d8bbwe\\"
              + (subdir + "\\" if subdir else "") + binary)
    monkeypatch.setattr(resolver_module, "find_executable", lambda *a: link)
    monkeypatch.setattr(resolver_module.os.path, "realpath", lambda path: target)

    location = ToolResolver(paths).system(os.path.splitext(binary)[0])

    assert location.origin == ToolOrigin.SYSTEM
    assert location.manager == "winget"
    assert location.package_id == package_id


def test_uv_tool_launcher_is_identified_by_bin_directory(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    uv_bin = tmp_path / "uv-bin"
    executable = uv_bin / ("yt-dlp.exe" if os.name == "nt" else "yt-dlp")
    monkeypatch.setenv("UV_TOOL_BIN_DIR", str(uv_bin))
    monkeypatch.setattr(resolver_module, "find_executable", lambda *a: str(executable))

    location = ToolResolver(paths).system("yt-dlp")

    assert location.origin == ToolOrigin.SYSTEM
    assert location.manager == "uv"
    assert location.package_id == "yt-dlp"


def test_custom_bin_directory_detector_is_used_without_resolver_changes(
    tmp_path, monkeypatch,
):
    paths = _paths(tmp_path)
    custom_bin = tmp_path / "custom-bin"
    executable = custom_bin / ("deno.exe" if os.name == "nt" else "deno")
    monkeypatch.setattr(resolver_module, "find_executable", lambda *a: str(executable))
    resolver = ToolResolver(paths, {
        "portable": InstallationDetector(
            kind="bin_directory",
            default_bin_dir=str(custom_bin),
        ),
    })

    location = resolver.system("deno")

    assert location.manager == "portable"
    assert location.package_id == "deno"


def test_exe_in_current_directory_is_not_a_system_tool(tmp_path, monkeypatch):
    """shutil.which на Windows сперва смотрит в текущую папку: ffmpeg.exe
    оттуда не «системный» (план 2, шаг 5.5)."""
    paths = _paths(tmp_path)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    (cwd / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")).write_bytes(b"planted")
    os.chmod(cwd / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg"), 0o755)
    monkeypatch.chdir(cwd)
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    monkeypatch.setenv("PATH", "." + os.pathsep + str(tmp_path / "empty"))

    location = ToolResolver(paths).system("ffmpeg")

    assert location.origin == ToolOrigin.MISSING


@pytest.mark.skipif(os.name != "nt", reason="PATHEXT и .cmd — Windows")
def test_cmd_shim_is_never_a_system_tool(tmp_path, monkeypatch):
    """yt-dlp.cmd раньше yt-dlp.exe в PATH: .cmd запустился бы через cmd.exe,
    и ссылка с «"&…&"» выполнила бы команду (план 3, шаг 7.1)."""
    paths = _paths(tmp_path)
    shim, real = tmp_path / "shim", tmp_path / "real"
    shim.mkdir()
    real.mkdir()
    (shim / "yt-dlp.cmd").write_text("@echo shim", encoding="ascii")
    (shim / "yt-dlp.exe.cmd").write_text("@echo shim", encoding="ascii")
    (real / "yt-dlp.exe").write_bytes(b"MZ")
    monkeypatch.setenv("PATH", os.pathsep.join([str(shim), str(real)]))

    location = ToolResolver(paths).system("yt-dlp")
    assert location.path.lower() == str(real / "yt-dlp.exe").lower()

    monkeypatch.setenv("PATH", str(shim))                 # только .cmd — не найден
    assert ToolResolver(paths).system("yt-dlp").origin == ToolOrigin.MISSING


def test_winget_package_folder_on_path_is_identified_as_winget(tmp_path, monkeypatch):
    """Ссылку в WinGet\\Links создать не удалось (без режима разработчика) —
    winget добавляет в PATH саму папку пакета (PortableInstaller.cpp): такой
    ffmpeg тоже обновляется через winget (план 4, шаг 11.6; R74)."""
    paths = _paths(tmp_path)
    exe = (r"C:\Users\tester\AppData\Local\Microsoft\WinGet\Packages"
           r"\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-8.0-full_build\bin\ffmpeg.exe")
    monkeypatch.setattr(resolver_module, "find_executable", lambda *a: exe)
    monkeypatch.setattr(resolver_module.os.path, "realpath", lambda path: exe)

    location = ToolResolver(paths).system("ffmpeg")

    assert (location.manager, location.package_id) == ("winget", "Gyan.FFmpeg")


def test_package_manager_executable_is_found_only_in_system_folders(tmp_path, monkeypatch):
    """winget.exe в папке программы не берётся; в папке PATH — абсолютный путь;
    абсолютный путь из конфига — как есть (R104)."""
    paths = _paths(tmp_path)
    system = tmp_path / "system"
    system.mkdir()
    (paths.app_dir / "winget.exe").write_bytes(b"planted")
    monkeypatch.setenv("PATH", os.pathsep.join([str(paths.app_dir), str(system)]))
    resolver = ToolResolver(paths)
    assert resolver.executable("winget") == ""
    (system / "winget.exe").write_bytes(b"real")
    assert resolver.executable("winget") == str(system / "winget.exe")
    assert resolver.executable("winget.exe") == str(system / "winget.exe")
    own = tmp_path / "own" / "uv.exe"
    own.parent.mkdir()
    own.write_bytes(b"uv")
    assert resolver.executable(str(own)) == str(own)


def test_machine_wide_winget_install_is_identified(tmp_path, monkeypatch):
    """winget для всех пользователей — Program Files\\WinGet\\Links|Packages
    (документация winget; R116)."""
    paths = _paths(tmp_path)
    exe = (r"C:\Program Files\WinGet\Packages"
           r"\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\bin\ffmpeg.exe")
    monkeypatch.setattr(resolver_module, "find_executable", lambda *a: exe)
    monkeypatch.setattr(resolver_module.os.path, "realpath", lambda path: exe)
    location = ToolResolver(paths).system("ffmpeg")
    assert (location.manager, location.package_id) == ("winget", "Gyan.FFmpeg")
