"""Реестр внешних инструментов: состав, Deno, инструменты из GitHub Releases."""

import asyncio
import json as _json
import os
from types import SimpleNamespace

import httpx
import pytest

from config import DEFAULT_FFMPEG_DOWNLOAD_URL, VersionError
from managers.tool_registry import DEFAULT_TOOLS, Aria2cTool, DenoTool, FfmpegTool, YtDlpTool
from managers.package_managers import package_manager_for, uv_requirement_with_extras


def test_default_registry_contains_deno():
    assert [tool.name for tool in DEFAULT_TOOLS] == [
        "yt-dlp", "deno", "ffmpeg", "aria2c",
    ]


def test_default_ffmpeg_download_uses_current_essentials_build():
    assert DEFAULT_FFMPEG_DOWNLOAD_URL == (
        "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
    )


def test_version_probes_are_declarative_argv():
    probes = {
        tool.name: tool.primary_binary(None).version_probe.args
        for tool in DEFAULT_TOOLS
    }
    assert probes == {
        "yt-dlp": ("--version",),
        "deno": ("--version",),
        "ffmpeg": ("-version",),
        "aria2c": ("--version",),
    }


def test_deno_version_and_self_update_command():
    tool = DenoTool()
    binary = tool.binaries(None)[0]
    assert tool.parse_version(
        binary,
        "Deno 2.9.4 (stable, release, x86_64-pc-windows-msvc)\n",
    ) == "2.9.4"
    assert tool.self_update_command(None, "deno.exe") == ["deno.exe", "upgrade"]


def test_deno_release_asset_matches_platform():
    name = DenoTool._asset_name()
    assert name.startswith("deno-") and name.endswith(".zip")
    assert ("windows" in name) is (os.name == "nt")


def test_winget_upgrade_uses_detected_package_id_without_tool_hardcode():
    adapter = package_manager_for("winget")
    command = adapter.upgrade_command("BtbN.FFmpeg.GPL.8.1")
    assert command[:5] == [
        "winget", "upgrade", "--id", "BtbN.FFmpeg.GPL.8.1", "--exact",
    ]


def test_winget_check_does_not_pass_proxy_by_default_but_config_can_add_it():
    """--proxy winget принимает только с разрешения администратора и без SOCKS:
    по умолчанию его нет (прокси — настройки winget); вернуть можно в config.json."""
    from config import CommandSpec, PackageManagerDef
    assert "--proxy" not in package_manager_for("winget").check_command("http://127.0.0.1:8080")
    custom = {"winget": PackageManagerDef(
        executable="winget", version_parser="winget_table",
        check=CommandSpec(("list",), {"proxy_url": ("--proxy", "{proxy_url}")}))}
    assert package_manager_for("winget", custom).check_command(
        "http://127.0.0.1:8080")[-2:] == ["--proxy", "http://127.0.0.1:8080"]


def test_uv_tool_upgrade_uses_detected_package_name():
    adapter = package_manager_for("uv")
    assert adapter.check_command(None) == []
    assert adapter.upgrade_command("yt-dlp") == [
        "uv", "tool", "upgrade", "yt-dlp",
    ]


_ENTRY = 'entrypoints = [{ name = "yt-dlp", install-path = "C:/bin/yt-dlp.exe" }]\n'


@pytest.mark.parametrize("receipt,expected", [
    ('requirements = [{ name = "yt-dlp" }]', "yt-dlp[curl-cffi,default]"),
    ('requirements = [{ name = "yt-dlp", extras = ["default"] }]', "yt-dlp[curl-cffi,default]"),
    ('requirements = [{ name = "yt-dlp", extras = ["secretstorage"] }]',
     "yt-dlp[curl-cffi,default,secretstorage]"),
    # Всё на месте — обычный upgrade.
    ('requirements = [{ name = "yt-dlp", extras = ["default", "curl-cffi"] }]', ""),
    # Особые установки: uv tool install молча потерял бы плагин, версию, источник, Python.
    ('requirements = [{ name = "yt-dlp" }, { name = "yt-dlp-get-pot" }]', ""),
    ('requirements = [{ name = "yt-dlp", specifier = "==2026.7.4" }]', ""),
    ('requirements = [{ name = "yt-dlp", git = "https://github.com/yt-dlp/yt-dlp" }]', ""),
    ('requirements = [{ name = "yt-dlp" }]\npython = "3.13"', ""),
    ('requirements = [{ name = "yt-dlp" }]\noptions = { prerelease = "allow" }', ""),
    # Незнакомый формат — как раньше.
    ('requirements = ["yt-dlp"]', ""),
    ('requirements = [', ""),
])
def test_uv_extras_are_added_only_to_a_plain_install(receipt, expected):
    assert uv_requirement_with_extras(f"[tool]\n{receipt}\n{_ENTRY}", "yt-dlp",
                                      YtDlpTool.UV_EXTRAS) == expected


def test_winget_available_version_parser_is_locale_independent():
    output = """
Имя                         ИД                    Версия  Доступно  Источник
-------------------------------------------------------------------------
FFmpeg GPL nightly          BtbN.FFmpeg.GPL.8.1  8.1.1   8.1.2     winget
"""
    assert package_manager_for("winget").parse_available_version(
        output, "BtbN.FFmpeg.GPL.8.1",
    ) == "8.1.2"
    # Таблица распознана, пакета нет — обновлений нет.
    assert package_manager_for("winget").parse_available_version(
        output, "Gyan.FFmpeg",
    ) == ""
    # Обновлений нет совсем: winget (код 0) пишет только сообщение, без таблицы.
    assert package_manager_for("winget").parse_available_version(
        "Не найдены установленные пакеты, соответствующие введенным условиям.",
        "BtbN.FFmpeg.GPL.8.1",
    ) == ""
    # Пакет в выводе есть, а таблицы нет (формат изменился) — «неизвестно».
    assert package_manager_for("winget").parse_available_version(
        "FFmpeg | BtbN.FFmpeg.GPL.8.1 | 8.1.1 | 8.1.2", "BtbN.FFmpeg.GPL.8.1",
    ) is None


@pytest.mark.parametrize("installed", ["< 7.1", "> 7.1"])
def test_winget_version_range_in_the_installed_column(installed):
    """winget пишет «< 7.1», когда установленная версия известна неточно:
    доступная — следующее поле, а не «7.1» (план 3, шаг 8.10)."""
    output = f"""
Name     Id           Version  Available Source
------------------------------------------------
FFmpeg   Gyan.FFmpeg  {installed}    7.1.1     winget
"""
    assert package_manager_for("winget").parse_available_version(
        output, "Gyan.FFmpeg") == "7.1.1"


def _ffmpeg_remote(status: int, body: str) -> str:
    async def run():
        transport = httpx.MockTransport(lambda _req: httpx.Response(status, text=body))
        async with httpx.AsyncClient(transport=transport) as client:
            return await FfmpegTool().fetch_remote_version(client, "https://x/ver")
    return asyncio.run(run())


def test_ffmpeg_remote_version_rejects_error_pages():
    assert _ffmpeg_remote(200, "8.0.1\n") == "8.0.1"
    with pytest.raises(httpx.HTTPStatusError):
        _ffmpeg_remote(503, "<html>503 Service Unavailable</html>")
    with pytest.raises(ValueError):
        _ffmpeg_remote(200, "<html>captive portal</html>")


# ── Инструменты из GitHub Releases ────────────────────────────────────────────

def _client(responses: dict, calls: list):
    def handler(request):
        calls.append(str(request.url))
        status, body = responses[str(request.url)]
        return httpx.Response(status, text=_json.dumps(body))
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _fetch(tool, status, body, url="https://api/rel"):
    async def run():
        async with _client({url: (status, body)}, []) as client:
            return await tool.fetch_remote_version(client, url)
    return asyncio.run(run())


def test_github_tools_read_version_from_tag():
    assert _fetch(YtDlpTool(), 200, {"tag_name": "2026.12.06"}) == "2026.12.06"
    assert _fetch(DenoTool(), 200, {"tag_name": "v2.9.9"}) == "2.9.9"
    assert _fetch(Aria2cTool(), 200, {"tag_name": "release-1.37.0"}) == "1.37.0"
    assert _fetch(YtDlpTool(), 200, {"message": "no tag"}) is VersionError.UNKNOWN


def test_github_rate_limit_is_an_error_not_missing_version():
    with pytest.raises(httpx.HTTPStatusError):
        _fetch(Aria2cTool(), 403, {"message": "API rate limit exceeded"})


def test_deno_install_reuses_release_from_version_check(tmp_path, monkeypatch):
    """Версия и ассет — из одного ответа: установка не делает второй запрос к API."""
    import managers.tool_registry as reg
    tool, calls, installed = DenoTool(), [], []
    api = "https://api/deno"
    asset = tool._asset_name()
    body = {"tag_name": "v2.9.9",
            "assets": [{"name": asset, "browser_download_url": "https://dl/deno.zip"}]}

    async def fake_install_zip(ctx, url, members, label):
        installed.append((url, members))

    monkeypatch.setattr(reg, "install_zip", fake_install_zip)

    async def run():
        async with _client({api: (200, body)}, calls) as client:
            assert await tool.fetch_remote_version(client, api) == "2.9.9"
            ctx = SimpleNamespace(client=client, download_url=api, ext=".exe")
            await tool.install(ctx)

    asyncio.run(run())
    assert calls == [api]
    assert installed == [("https://dl/deno.zip", {"deno.exe"})]


def test_release_without_tag_is_not_cached():
    """Ответ без тега не «залипает»: установка спросит API снова."""
    tool, calls = DenoTool(), []
    answers = iter([(200, {"message": "no tag"}), (200, {"tag_name": "v2.9.9"})])

    def handler(request):
        calls.append(1)
        status, body = next(answers)
        return httpx.Response(status, text=_json.dumps(body))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            assert await tool.release(client, "https://api/deno") is None
            rel = await tool.release(client, "https://api/deno")
            assert rel.tag == "v2.9.9"

    asyncio.run(run())
    assert len(calls) == 2
