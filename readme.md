# SaveMedia

**A convenient graphical interface for yt-dlp + aria2c**

Download videos, playlists, Shorts, music and any other content from YouTube, VK, Rutube, Telegram and dozens of other sites — beautifully, quickly and ad-free.

![SaveMedia](SaveMedia.png)

## ✨ Features

- **Modern, pleasant interface** built with Flet (Python)
- Support for **thousands of sites** via yt-dlp
- Download video, audio, playlists, subtitles
- System-first discovery and automatic updates for yt-dlp, Deno, ffmpeg and aria2c
- Dark theme + persistence of settings and window position
- Download history
- Background operation + notifications
- Localization (Russian + English)
- Proxy, cookies, custom yt-dlp arguments
- Thumbnail previews

## 📸 Screenshots

![Main Screen](images/download.png)

![Settings Screen](images/settings.png)

![History Screen](images/history.png)

## 🚀 Quick start

### Installation

1. Download the latest version from [Releases](https://github.com/godsfear/SaveMediaClasses/releases)
2. Extract the archive
3. Run `SaveMedia.exe` (Windows) or `python main.py` (all platforms)

### Or from source

```bash
git clone https://github.com/godsfear/SaveMediaClasses.git
cd SaveMediaClasses

# uv is recommended
uv sync
uv run python main.py
```

### Where data is stored

Settings (`config.json`), download history (`savemedia.db`), the log
(`savemedia.log`) and app-managed tools (`tools/`) live next to the program:
next to `SaveMedia.exe` in a release build, or in the repository root when run
from source. If that folder is not writable, the app uses a per-user folder
instead: `%LOCALAPPDATA%\savemediaclasses` on Windows,
`~/Library/Application Support/savemediaclasses` on macOS,
`$XDG_DATA_HOME/savemediaclasses` (or `~/.local/share/savemediaclasses`) on Linux.

These files are created on first run and are not part of the repository.

If the program folder already holds your data but has become read-only (for
example, an antivirus blocked writing), the app copies `config.json`,
`cache.json`, the history and saved `.torrent` files to the per-user folder
once and works there; the originals are kept. The copy remembers where and
when it was made (`copied-from.txt`): when the program folder is writable
again, it is used only if its data changed after the copy, so the app never
silently rolls your settings and history back. If both copies changed, the
program folder wins and the profile's data is set aside in its `backup`
folder (the app tells you where). If the newer data is in a folder that is
still read-only, the app says so at startup and uses the older copy until
writing is allowed; it also tells you when the profile holds data copied from
another SaveMedia folder. Tools already downloaded next to the program are
still used after the move.

A `config.json` or history database that cannot be read is never overwritten:
it is moved to the `backup` subfolder of the data folder
(`config.json.broken-<time>`, `savemedia.db.corrupt-<time>`), and the app
starts with defaults or an empty history and tells you where the file went.

The default download folder is your Windows **Downloads** folder, including one
you moved to another drive (Properties → Location).

Self-update (About → install) replaces the program files in place and keeps
your data. The download is checked against `SaveMedia_win64.zip.sha256` before
anything is replaced. Files of the previous release that the new one no longer
ships are removed — only those named in the release's own file list
(`SaveMedia.files`), so anything else in the folder, `tools/` and your data are
left alone. It saves a copy of every file it replaces or removes and puts it
back if copying fails — or if the new version does not start within two
minutes or does not show its window; the app then starts the previous version
and shows where the logs are (`%TEMP%\SaveMedia-update.log` for robocopy and
`%TEMP%\SaveMedia-update-transcript.log` for the installer). If the installer
cannot start at all (for example, blocked by antivirus), the app stays open.
If settings cannot be saved when the app closes (the file is read-only or
locked), the app asks before closing without saving. Releases are published
by hand after the build is checked, so the app only offers a release once it
is public.

`config.json` stores **only what you changed** (schema 2, since 1.3.0): anything
you did not override — tool URLs, commands, timeouts, colours — follows the
defaults of the installed release. Tool versions and the time of the last check
live separately in `cache.json`; deleting it is harmless. When 1.3.0 first opens
a config written by 1.2.x or earlier, it keeps a copy as `config.json.v1.bak`
(an older release can read the new file too, but falls back to defaults for
values it does not find there). To go back to 1.1.x or older, restore
`config.json.v1.bak` or reset the light theme: those releases fill the missing
light colours with dark defaults. A config saved by a newer release is read but
never overwritten.

## 🛠 Requirements

Python 3.14+ (the version the release build and CI use)

The app first uses tools already installed on the system. Missing or
non-updatable dependencies (yt-dlp, Deno, ffmpeg and aria2c) are installed into
the app-managed `tools` directory as a fallback.

Downloaded yt-dlp builds are checked against the `SHA2-256SUMS` file of the
same release folder before they are run, and SaveMedia updates against the
`SaveMedia_win64.zip.sha256` published with each release. A custom yt-dlp
download URL must therefore have `SHA2-256SUMS` next to the file.

### External tool manifests

Version probes, self-update commands, package-manager commands and installation
detectors are declarative and can be overridden in `config.json` — add only the
keys you want to change, the rest comes from the release defaults. Commands are
stored as argv arrays and are never evaluated by a shell. For example:

```json
{
  "tools": {
    "deno": {
      "binaries": {
        "deno": {"version_probe": {"args": ["--version"]}}
      },
      "self_update": {"args": ["upgrade"]}
    }
  },
  "tooling": {
    "package_managers": {
      "uv": {
        "executable": "uv",
        "upgrade": {"args": ["tool", "upgrade", "{package_id}"]}
      }
    }
  }
}
```

Only allowlisted placeholders are accepted: `{package_id}` for upgrades and
`{proxy_url}` for optional package checks. Invalid command overrides fall back
to the built-in manifest.

A yt-dlp installed with `uv tool install yt-dlp` gets the `default` and
`curl-cffi` extras on its next update, so it has the same dependencies as the
official executable. Installs with plugins (`--with`), a pinned version or a git
source, and a custom `upgrade` command, are updated as they are.

winget uses its own proxy settings: the app does not pass `--proxy` to it by
default (winget accepts it only when an administrator enables
`ProxyCommandLineOptions`, and it does not support SOCKS). If your winget allows
it, add `"optional_args": {"proxy_url": ["--proxy", "{proxy_url}"]}` to
`tooling.package_managers.winget.check`; `"optional_args": {}` removes such
arguments again.

📖 How to use

Paste a link → choose a format → click "Download"
You can add several links at once
In settings: proxy, save folder, language, default quality, etc.

Videos are merged into mp4. For another container type, for example,
`--merge-output-format mkv` in the additional yt-dlp arguments (off by default,
turn them on with the switch next to the field), or change the default
in `config.json`: `tools.yt-dlp.parameters.video.args`. Neither applies to MP3.

Custom yt-dlp arguments follow the Windows command-line rules (the same ones
yt-dlp itself uses): backslashes in paths are kept as typed
(`--cookies C:\Users\me\cookies.txt`), paths with spaces go in double quotes
(`--cookies "C:\My Files\cookies.txt"`), and a folder path that ends with a
backslash needs it doubled before the closing quote
(`--ffmpeg-location "C:\My Tools\\"`). Single quotes do not group words.
The download folder is set in the app (`-P` in the arguments is overridden).

yt-dlp configuration files: the app passes `--ignore-config`, so a
`yt-dlp.conf` in the download folder or next to `yt-dlp.exe` is never read (a
torrent or a browser could drop one there). Your personal config is still
used: the first of `%APPDATA%\yt-dlp.conf`, `%APPDATA%\yt-dlp\config`,
`%APPDATA%\yt-dlp\config.txt` (and the XDG / `~/.yt-dlp` locations yt-dlp
documents) is passed explicitly with `--config-locations`. aria2c runs with
`--no-conf=true`.

## 🛣️ Roadmap

Settings presets (music / 4K / audiobook, etc.)

## 🙏 Acknowledgements

yt-dlp — the foundation of the project

Flet — the UI framework

## 📄 License
MIT License. See the LICENSE file.
