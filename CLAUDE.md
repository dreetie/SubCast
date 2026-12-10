# CLAUDE.md

Guidance for Claude Code (or any AI coding assistant, or a human) working on a fork of SubCast.

## What this is
SubCast is a local desktop app that casts a video file or HTTP(S) stream to a Chromecast with real subtitle tracks. It is one Python file plus installers. The UI is a local web page served by the same process.

The project is provided as is and is not actively maintained upstream. Forks are welcome under GPL-3.0-or-later: a fork you distribute must stay GPL and ship its source.

## Layout
| File | Purpose |
|---|---|
| `subcast.py` | The whole app: config, ffmpeg handling, subtitle parsing, Chromecast control, HTTP server, API and the HTML/JS UI (at the end of the file). |
| `install.sh` | Linux installer/uninstaller (`--uninstall`). Bash. Creates `.venv`, a `.desktop` entry, `~/.local/bin/subcast`, optional ufw rules. |
| `install.ps1`, `install.bat`, `uninstall.bat` | Windows installer (PowerShell, CRLF line endings). Untested. |
| `requirements.txt` | Python dependencies (only `PyChromecast`). |
| `tests/smoke_test.py` | Automated smoke test of the local server with the fake Chromecast (see below). |
| `make-release.sh` | Builds `dist/SubCast-<version>.zip` from the committed tree with `git archive`. |
| `subcast.png`, `subcast.ico` | Icons. |

Sections inside `subcast.py` are marked with `# ===== name ==` banners: config, ffmpeg, online (Stremio/OpenSubtitles), subtitles, fast MKV/MP4 subtitle reading, media, HLS, chromecasts, app (`State`), QR, HTTP server, API, startup, UI.

Key pieces:
- `Config`: JSON settings in `~/.config/subcast/config.json` (Linux) or `%APPDATA%\SubCast\config.json` (Windows). `DEFAULTS` lists every key. `sub_langs = None` means "system language, then English" (`system_sub_langs()`).
- `Media`: probes a source with ffprobe, lists audio/subtitle tracks and plans the playback route (direct, remux or transcode) in `Media.plan()`.
- `device_caps()`: decides what a Chromecast can play from its model name. Keep it generic.
- `HlsProducer`: the experimental "live embedded subtitles" path for online streams.
- `State`: the app state and all playback control. `api_post()` maps `/api/*` calls to it.
- `_Redact`: masks keys and tokens in the log. Every log line about URLs must go through it.

## Running and testing
Run the smoke test after every change (quit any running SubCast first; it uses port 8642):

```sh
.venv/bin/python tests/smoke_test.py
```

It starts SubCast with the fake Chromecast and checks the API key, the Host check, CORS (none on the API, present on media URLs and their preflight), the QR image, passing a file to a running instance, casting, and that the log file stays clean. It does not cover real Chromecasts, HLS from online streams, or Windows.

For anything else, test by hand with the built-in fake Chromecast:

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
XDG_CONFIG_HOME=/tmp/sc-cfg XDG_CACHE_HOME=/tmp/sc-cache SUBCAST_FAKE=1 .venv/bin/python subcast.py --no-browser
```

- `SUBCAST_FAKE=1` adds two fake devices ("Living room (test)" and "Bedroom (test)") that accept loads and reports playback progress. It does not decode video.
- `SUBCAST_FAKE_HLSFAIL=1` makes the fake device refuse HLS, to test the H.264 fallback.
- Every API call needs the `X-Key` header (or `?k=`): the `token` value from `config.json`, also from localhost. Requests whose `Host` is a domain name are refused (DNS-rebinding guard), and only `/m/...` media URLs send CORS headers.
- Example: `curl -H "X-Key: $K" http://127.0.0.1:8642/api/state`.
- Make small test videos with ffmpeg (`-f lavfi -i testsrc`) and mux in `.srt` tracks with a `language=` tag.
- `python3 -m py_compile subcast.py` catches syntax errors in the Python part. The JS in the UI string is not checked by this, so open the UI in a browser after UI changes.

Real playback quality, real Chromecast models and Windows can only be tested on real hardware. Say clearly in commits and PRs what was tested for real and what only in fake mode.

## House rules
- **Device-agnostic and general.** No hardcoded device names, IPs, models, languages, locales, paths or services that reflect one user's setup. Defaults must make sense for anyone. Personal preferences belong in `config.json`, not in code.
- **No secrets.** Never log or commit API keys, debrid tokens or session keys. Stream links can contain debrid keys: keep `_Redact` working.
- **Be gentle with remote servers.** Online streams (debrid CDNs) must be read sequentially. No bursts of range requests and no retry loops on refusals: they get user accounts blocked.
- **Single file, minimal dependencies.** Prefer the Python standard library. A new dependency needs a GPL-compatible license and an entry in `THIRD-PARTY-NOTICES.md`.
- **Don't bundle ffmpeg** in releases unless you also comply with its license (GPL builds need source).
- Keep user-facing text in plain English.

## Security rules
SubCast's server listens on the local network (the Chromecast and the phone remote must reach it) over plain HTTP. Keep it locked down:
- **Token on every API call**, also from localhost (`Handler.authorized()`). `/api/ping` is the only open route and reveals nothing but the version. Never add another unauthenticated route.
- **Validate the Host header** (`Handler.host_ok()`): only IP addresses and `localhost`. This blocks DNS rebinding from web pages.
- **No wildcard CORS on the API.** The one exception: the `/m/<session-token>/...` media URLs (stream, HLS playlists and segments, WebVTT) must send `Access-Control-Allow-Origin: *` and answer preflights, because the Chromecast's web receiver fetches them cross-origin. They are protected by the per-session token instead. Keep `Referrer-Policy: no-referrer`.
- **Keep the key out of URLs where possible.** The UI moves `?k=` into `sessionStorage` and removes it from the address bar. Elements that can't send headers (like `<img src>`) add `?k=` themselves. Media URLs use the separate per-session token, because a Chromecast can't send headers.
- **Restrict file access.** `/api/browse` stays inside `browse_roots()` (home folder and extra drives). Opening accepts only `http(s)://` links or existing local files, so ffmpeg pseudo-protocols (`concat:`, `file:`, …) can't be injected.
- **Redact secrets in logs.** Every log line that can contain a URL goes through `_Redact`. Never log the token, debrid keys or Stremio session keys.
- **Subprocesses as argument lists**, never `shell=True`. Quote variables in shell scripts and use bash arrays for command lines.
- **Narrow firewall rules.** Only TCP 8642–8651 and UDP 5353. On Windows, use `profile=private` only. Ask before changing a firewall.
- **Protect stored secrets.** `config.json` holds the token and the Stremio session key, so keep it `0600` on Linux and never store passwords.
- **Before a release**, check:
  - no secrets, personal names, paths, device names or local IPs in tracked files, commits or the PR;
  - `tests/smoke_test.py` passes;
  - the README's "What was tested" is honest.
- Bump `VERSION` in `subcast.py` for a release, then run `sh make-release.sh` and attach the zip to a GitHub release.
