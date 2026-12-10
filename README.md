# SubCast 📺💬

Cast a video **with subtitles** from your computer to a Chromecast.

SubCast plays local video files and online video streams (for example stream links copied from Stremio) on a Chromecast, and sends the subtitles along as a real subtitle track. You can switch subtitles on and off, shift them, resize them and pick another track while you watch, without restarting the video.

![](subcast.png)

> **Provided as is.** SubCast is a hobby project. It was fully "vibe coded", meaning written with AI coding assistants. It is **not actively maintained**: issues and pull requests may never get an answer. It comes with no warranty of any kind (see [License](#license)). You are welcome to fork it and make it your own; [CLAUDE.md](CLAUDE.md) explains how the code is laid out.

## Contents
- [What it does](#what-it-does)
- [What was tested](#what-was-tested)
- [What gets installed](#what-gets-installed)
- [Installing](#installing)
- [Using it](#using-it)
- [Updating](#updating)
- [Problems?](#problems)
- [Privacy](#privacy)
- [Technical notes](#technical-notes)
- [License](#license)

## What it does

- Casts local files (MKV, MP4, AVI, MOV, WebM, TS, …) and HTTP(S) video streams to any Chromecast on your network.
- Finds subtitles by itself:
  - `movie.srt`, `movie.en.srt`, `movie.english.srt`, … next to `movie.mkv`;
  - a `Subs/` subfolder;
  - text subtitles inside the MKV/MP4, and picture subtitles (PGS/VobSub), which are burned into the picture;
  - online subtitles from OpenSubtitles (the same source Stremio uses);
  - or any subtitle file you pick yourself.
- Picks the lightest way to play each video:
  - 🟢 **Direct**: a video the Chromecast can already play is served as is. No CPU load, and seeking works fully.
  - 🔵 **Remux**: the picture is copied 1:1 and only the audio is converted (for example DTS or TrueHD to AAC). This is very light for your computer.
  - 🟠 **Convert**: the picture is converted to H.264 1080p, using your graphics card (NVIDIA, Intel or AMD) when possible. This happens only when the Chromecast cannot play the original picture, or for picture subtitles.
- Lets you change subtitles in real time: on/off, size, background, delay (−2 s to +2 s) and **🎯 Sync to a line** for subtitles that are seconds or minutes off.
- Remembers where you stopped, and can optionally sync your watch position with a Stremio account.
- Can be controlled from your phone on the same Wi-Fi via a QR code.
- Repairs badly encoded subtitle files (for example `Ã©` instead of `é`).

## What was tested

Be aware of what has and has not been tried:

| Area | Status |
|---|---|
| **Linux** with a **Chromecast Ultra** | Used in daily practice by the author: local files, online streams, remux of 4K HEVC, conversion to H.264 (including HDR/Dolby Vision sources), and embedded subtitles from online streams. |
| **Linux** with a **Chromecast with Google TV** | Tested by the author: playback, and moving playback between this device and a Chromecast Ultra. |
| Logic without a real Chromecast | Checked with SubCast's built-in test mode (a fake Chromecast). This tests which playback route SubCast chooses and which ffmpeg command it builds. It does **not** test picture quality. |
| **Windows 10/11** | **Untested.** The installer and Windows code paths exist but have not been tried yet. Feedback is welcome, but see the note above about maintenance. |
| Other Chromecast models, TVs with Google TV and Android TV devices | **Untested.** SubCast decides what a device can play from its model name and falls back to H.264 if a device refuses the original picture, so they should work, but this has not been verified. |
| macOS | Not supported. |

## What gets installed

The installers only install what SubCast needs, and only for your user where possible.

| What | Where | Why |
|---|---|---|
| **Python 3.9+** | System (Linux package manager) or your user (Windows, via `winget`) | SubCast is a Python program. Only installed if missing. |
| **ffmpeg** (includes `ffprobe`) | System (Linux package manager) or your user (Windows, via `winget`, package `Gyan.FFmpeg`) | Reads and converts video and subtitles. Only installed if missing. |
| **python3-venv** and **python3-tk** (Linux) | System package manager | To make SubCast's private Python environment, and an optional native file picker. Only installed if missing. |
| **pychromecast** and its dependencies (`zeroconf`, `protobuf`, `casttube`, `ifaddr`) | `.venv` inside the SubCast folder | Talks to the Chromecast. Kept separate from the rest of your system. |
| **Shortcuts** | Linux: app menu entry and a `subcast` command in `~/.local/bin`.<br>Windows: desktop, Start menu, *Send to*, and a right-click entry for video files. | To start SubCast and open videos with it. |
| **Firewall rules** (asked first) | Linux with ufw: TCP 8642–8651 and UDP 5353. Linux with firewalld: the installer only shows the command.<br>Windows: an inbound rule for the same ports, for **private networks only** (asks for admin rights once). | The Chromecast must be able to fetch the video from your computer, and SubCast finds Chromecasts via mDNS. |

SubCast stores its settings and log in `~/.config/subcast/` (Linux) or `%APPDATA%\SubCast\` (Windows), and temporary files in `~/.cache/subcast/` or `%LOCALAPPDATA%\SubCast\cache`.

ffmpeg is **not** included in the SubCast download. It is installed separately from your system's package source, so it gets updates and security fixes from there.

## Installing

1. Download `SubCast-<version>.zip` from the [Releases page](../../releases) (not the "Source code" links).
2. Unzip the `SubCast` folder to a place where it can stay, for example `~/Apps/SubCast` or `Documents\SubCast`. The installer links to this folder, so don't move it afterwards.

**Linux**
```bash
cd SubCast
bash install.sh
```
If needed, this installs `ffmpeg`, `python3-venv` and `python3-tk` with apt, dnf, pacman or zypper (it asks for your password through `sudo`). If ufw is active, it asks before opening the ports. On other distributions, install Python 3.9+ and ffmpeg yourself first.

**Windows 10/11 (untested)**
1. Double-click **`install.bat`**. If needed, Python and ffmpeg are installed automatically via `winget`.
2. Windows asks once for admin rights for a **firewall rule**. Click *Yes*, otherwise the Chromecast cannot fetch the video.
3. Make sure your home network is set to **Private** (Settings → Network & internet → your Wi-Fi or Ethernet → Network profile type). The firewall rule only applies to private networks, so SubCast does not work on networks marked Public, such as a café's Wi-Fi.

## Using it

Start SubCast in one of these ways:
- From the app menu (Linux), the desktop icon (Windows), or by typing `subcast` in a terminal (Linux).
- **Drag a video** onto the SubCast icon.
- **Right-click a video**: *Open with → SubCast* (Linux), or *Cast with subtitles (SubCast)* (Windows; on Windows 11 under *Show more options*).

SubCast opens as a small app window (a local web page). Then:
1. Choose a video with *📂 Choose a video*, or paste a file path or stream link and click *Open*.
2. Pick your Chromecast, the audio track and the subtitles.
3. Click **▶ Cast**.

While watching you have pause, ±10 s / ±30 s, a seek bar, volume, subtitles on/off, bigger/smaller, a black background behind the text, delay buttons and **🎯 Sync to a line**.

The start screen lists your last 3 videos and streams, and offers to continue where you stopped. SubCast quits by itself after 30 minutes without use, or with the *⏻ Quit* button at the top.

To move playback to another Chromecast, just pick it in the Chromecast list while a video plays. SubCast stops the first one and continues on the new one at the same spot, with the same audio and subtitle settings.

### Preferred subtitle languages
Under **Settings → Preferred subtitle languages**, enter your languages in order of preference, for example `en, fr` or `English, French`, and click *Save*. SubCast then picks the first matching subtitle track by itself, and online results in those languages are listed first.

If you leave it empty, SubCast uses your computer's language, then English. The setting is saved in `config.json` as `sub_langs`.

### Subtitles out of sync? 🎯 Sync to a line
Subtitles made for a different release are often seconds off (another cut, a different intro, or 23.976 vs 25 fps).
1. Pause at a moment where someone is speaking.
2. Click **🎯 Sync to a line**. A list of all subtitle lines opens.
3. Type a few words you hear (or scroll) and click the matching line.

SubCast shifts all subtitles so that line appears now. If the subtitles slowly drift off later, do it a second time at least 5 minutes further. With two points SubCast also corrects the speed difference. Click the delay value to reset.

For fine-tuning there are buttons for −2 s, −0.5 s, −0.1 s, +0.1 s, +0.5 s and +2 s. *+* shows the subtitles later, *−* earlier.

### Phone remote 📱
Under **Settings** (click the heading to unfold it) there is a QR code and a link to control SubCast from a phone on the same Wi-Fi. The QR code is made by SubCast itself; no online service is used.

⚠️ **Use the phone remote only on a network you trust**, such as your home Wi-Fi. The link contains SubCast's secret key and works over plain HTTP, so anyone who can see your network traffic or gets hold of the link can control SubCast and browse your video folders. Don't share the link or a screenshot of the QR code. To make a new key, quit SubCast, remove the `token` line from `config.json` and start it again.

### Online streams and Stremio (optional)
SubCast can play any direct HTTP(S) video link. Stremio users can copy a stream link (right-click the stream → *Copy stream link*; the name differs per version), paste it into SubCast and click *Open*. If the stream comes from Stremio's own streaming server, Stremio must stay open.

SubCast is careful with links from debrid services (TorBox, Real-Debrid, …):
- A resolve link is resolved once and the direct link is reused for 3 hours, because every new resolve makes the service create a new download link, and too many requests get you blocked for a while.
- Subtitles embedded in an online stream are never read by jumping around in the file. SubCast reads them along with the video it is already streaming (see *Live embedded subtitles* below), so no extra requests go to the service.

**Online subtitles (OpenSubtitles):** click *🌐 Search subtitles online*. Title, season and episode are taken from the file name. Your preferred languages are listed first, and the version that best matches your release gets a ★. This also works for local files.

**Stremio account link:** under *Settings* you can link a Stremio account. SubCast then offers to continue where you stopped in Stremio, and (if you leave the option on) writes your position back so *Continue watching* in Stremio stays right. SubCast does not store your password, only the session key Stremio returns, in `config.json`. Without a link, SubCast remembers positions itself.

### Live embedded subtitles (online streams) — experimental
When you pick a subtitle track that is embedded in an online stream, SubCast sends the video to the Chromecast as **HLS**:
- One ffmpeg process reads the stream once, from start to end, like normal playback, and stays at most about 90 s ahead of what you watch.
- It cuts the picture into 4-second pieces and writes out the subtitle lines it passes.
- Starting takes a few seconds longer, and subtitles are only known up to where the stream has been read. Seeking far ahead restarts reading at the new spot.
- If your Chromecast cannot play the original picture via HLS (for example 4K HEVC on some models), SubCast tries once more with H.264 1080p, and remembers this per Chromecast (`hls_h264_devices` in `config.json`; remove a device there to test again).
- If that fails too, SubCast switches to the normal stream at the same spot, without those embedded subtitles. Use online subtitles then.

### Everything changes in real time
Subtitle on/off, another subtitle track, delay, size and background apply immediately. SubCast gives the Chromecast the same subtitles at several delays (−3 s to +3 s), so a delay change is just a switch to another track. The video only reloads, at the same spot, when you go outside that range, pick another audio track, or *Sync to a line* changes the speed correction.

## Updating

**Do I need to update anything?** Usually not. SubCast works with the ffmpeg and pychromecast versions it was installed with. Update when:
- casting or finding your Chromecast stops working, for example after a Chromecast firmware update (update **pychromecast**);
- your system offers ffmpeg updates. ffmpeg reads video files and streams from the internet, so its **security fixes** matter. Just keep your normal system updates on.

**pychromecast:** run the installer again: `bash install.sh` (Linux) or `install.bat` (Windows). It upgrades pychromecast and its dependencies to the newest version inside SubCast's own `.venv`. Nothing else on your system changes.

**ffmpeg:**
- Linux: it updates with your normal system updates (`sudo apt upgrade`, `sudo dnf upgrade`, `sudo pacman -Syu`, …).
- Windows: `winget upgrade Gyan.FFmpeg`.

**SubCast itself:** download the new zip, unzip it over your existing SubCast folder, and run the installer again. Your settings, positions and Stremio link are stored outside the folder, so they are kept.

## Problems?
- **No Chromecast found**: is your computer on the same network? Click *＋ IP* and enter the Chromecast's IP address (Google Home app → device → ⚙ → Device information).
- **The Chromecast does not fetch the video**: a firewall is blocking it. Run the installer again and allow the firewall rule. On Windows, your network must be set to **Private**.
- **Black screen**: turn on *Compatibility mode* in Settings (always converts to H.264).
- **A debrid service refuses a stream** ("limit", "refused"): wait a while. If one stream stays blocked, remove it from your debrid dashboard and add it again.
- **Embedded subtitles of an online stream do not appear**: look in the log for lines with `HLS`. They show what the Chromecast fetched and, if it refused, its error code. Use online subtitles instead.
- **Log file**: `~/.config/subcast/subcast.log` (Linux) or `%APPDATA%\SubCast\subcast.log` (Windows). API keys and tokens in stream links are masked, but check a log before you share it.

**Uninstall:** `bash install.sh --uninstall` (Linux) or `uninstall.bat` (Windows), then delete the SubCast folder. Your settings folder (see above) can be deleted by hand.

## Privacy
SubCast runs on your own computer. It contacts these online services only when you use the feature:
- **OpenSubtitles** (via `opensubtitles-v3.strem.io`) and **Cinemeta** (`v3-cinemeta.strem.io`) for online subtitles: only the title or IMDb id is sent.
- **Stremio** (`api.strem.io`), only if you link your account.
- The stream links you open yourself.

SubCast also looks up which network address your computer uses by opening a UDP socket toward `8.8.8.8`; no data is sent.

**Security.** SubCast listens on your local network (ports 8642–8651) so the Chromecast and your phone can reach it. Every control request needs a secret key, the built-in file browser stays inside your home folder and extra drives, and traffic is plain HTTP, as the Chromecast requires. Only use SubCast on networks you trust.

## Technical notes
- One Python file, `subcast.py`. The only Python package is `pychromecast`. ffmpeg and ffprobe are found on your `PATH`, or in an `ffmpeg/` folder next to `subcast.py`.
- The interface is a local web page on port 8642 (up to 8651 if taken), opened in an app window of Edge, Chrome, Chromium or Brave when available, otherwise in your default browser.
- Subtitles are converted to WebVTT and sent as Chromecast text tracks, drawn by the Chromecast itself. Picture subtitles (PGS/VobSub) are burned in.
- Live embedded subtitles use fragmented-MP4 HLS (an EVENT playlist) with one WebVTT playlist per delay step.
- Test mode without a Chromecast: `SUBCAST_FAKE=1 python3 subcast.py`.

## License
SubCast is free software: you can use, study, share and change it under the terms of the **GNU General Public License, version 3 or later** ([LICENSE](LICENSE)). If you distribute SubCast or a modified version, you must make the source code available under the same license. SubCast is distributed **without any warranty**.

Third-party software and services used by SubCast are listed in [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).

SubCast is an independent project. It is not affiliated with or endorsed by Google, Stremio, OpenSubtitles or any debrid service. Chromecast is a trademark of Google LLC. SubCast does not provide any video content; you are responsible for having the right to watch what you cast.
