# Third-party notices

SubCast itself is licensed under the GNU General Public License v3.0 or later (see `LICENSE`).
SubCast does **not** include or redistribute any of the software below. The installers download
it from the official package sources on your computer, and it stays under its own license.

## Python packages (installed by the installer into SubCast's `.venv`)

| Package | License | Project |
|---|---|---|
| PyChromecast | MIT | https://github.com/home-assistant-libs/pychromecast |
| zeroconf (python-zeroconf) | LGPL-2.1-or-later | https://github.com/python-zeroconf/python-zeroconf |
| protobuf | BSD-3-Clause | https://github.com/protocolbuffers/protobuf |
| casttube | MIT | https://github.com/ur1katz/casttube |
| ifaddr | MIT | https://github.com/pydron/ifaddr |

These licenses are compatible with GPLv3. The exact versions depend on when you run the installer.

## External programs (installed separately, not bundled)

| Program | License | Notes |
|---|---|---|
| FFmpeg / ffprobe | LGPL-2.1-or-later, or GPL-2.0-or-later / GPL-3.0 depending on the build | Installed from your Linux distribution or, on Windows, via winget (package `Gyan.FFmpeg`, a GPL build). SubCast runs ffmpeg as a separate program. https://ffmpeg.org/legal.html |
| Python | PSF License | https://www.python.org |

If you redistribute SubCast together with an FFmpeg build, you must follow FFmpeg's license for that build as well (for GPL builds: provide the corresponding FFmpeg source code).

## Online services (used only when you use the feature)

- **Cinemeta** and **OpenSubtitles v3** add-ons, operated by the Stremio project (`v3-cinemeta.strem.io`, `opensubtitles-v3.strem.io`): title lookup and subtitle search. Subtitles are subject to the terms of OpenSubtitles.
- **Stremio API** (`api.strem.io`): only when you link a Stremio account.

SubCast is not affiliated with or endorsed by Google, Stremio, OpenSubtitles or FFmpeg.
"Chromecast" and "Google TV" are trademarks of Google LLC.
