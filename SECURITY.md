# Security

SubCast is a hobby project that is provided as is and **not actively maintained**. Security fixes are not guaranteed. If you find a problem, report it privately through GitHub's *Report a vulnerability* button on the Security tab (if enabled) or open an issue without exploit details. Forks are welcome to fix and publish improvements themselves.

This file records how SubCast is secured, what a static security review of version 1.4.3 found, and what was changed in 1.4.4.

## How SubCast is exposed

SubCast runs a small HTTP server on your computer (ports 8642–8651, all network interfaces). It has to listen on the local network, not only on `127.0.0.1`, because:
- the **Chromecast** fetches the video, subtitles and HLS pieces from your computer, and
- the optional **phone remote** opens the control page from another device.

The Chromecast cannot send custom headers or use HTTPS with a self-signed certificate, so this traffic is plain HTTP. **Use SubCast only on networks you trust.**

## Runtime files

The download contains no config, log or secret files. SubCast creates these at runtime:

| What | Linux | Windows | Contains |
|---|---|---|---|
| Settings | `~/.config/subcast/config.json` (or `$XDG_CONFIG_HOME/subcast/`) | `%APPDATA%\SubCast\config.json` | Settings, the secret API `token`, recent items, resume positions, and if you link Stremio: your Stremio e-mail (`stremio_user`) and session key (`stremio_auth`), never your password. File mode `0600` on Linux; on Windows it relies on your user profile's permissions. |
| Log | `~/.config/subcast/subcast.log` | `%APPDATA%\SubCast\subcast.log` | Activity. UUIDs, long tokens and URL parameters named like `key`, `token`, `auth`, `pass`, `secret` or `sig` are masked. Still check a log before sharing it. |
| Cache | `~/.cache/subcast/` (or `$XDG_CACHE_HOME/subcast/`) | `%LOCALAPPDATA%\SubCast\cache` | Temporary HLS video pieces and subtitles. Cleaned while watching and on stop. |
| Python environment | `.venv/` in the SubCast folder | `.venv\` in the SubCast folder | pychromecast and its dependencies. |
| Shortcuts | `~/.local/share/applications/subcast.desktop`, `~/.local/bin/subcast` | Desktop, Start menu, *Send to*, right-click entries under `HKCU\Software\Classes\SystemFileAssociations` | Launchers only. |
| Firewall | ufw rules for TCP 8642–8651 and UDP 5353 (asked first) | Inbound rules "SubCast (Chromecast)" and "SubCast (discovery)", private profile | Lets the Chromecast reach SubCast and lets SubCast find Chromecasts. |

`bash install.sh --uninstall` / `uninstall.bat` remove the environment, shortcuts and (Windows) firewall rules. The settings and cache folders can be deleted by hand.

## Review findings and what was done

### Medium / notable

| # | Finding (1.4.3) | Status in 1.4.4 |
|---|---|---|
| M1 | Requests from `127.0.0.1`/`::1` skipped the token check, and every response sent `Access-Control-Allow-Origin: *`. A local process, or a web page using DNS rebinding, could use the API. | **Fixed.** Token always required; `Host` header must be an IP address or `localhost`; CORS only on Chromecast media URLs. |
| M2 | The phone-remote link carries the token in the URL over plain HTTP. | **Mitigated.** The token is removed from the address bar and history after loading, and `Referrer-Policy: no-referrer` is sent. The token still travels in the first request, so the README warns to use the remote only on trusted networks. |
| M3 | `/api/browse` listed any folder on the system. | **Fixed.** Limited to your home folder and extra drives. |
| M4 | Windows firewall rules used `profile=any`. | **Fixed.** `profile=private`. |
| M5 | SubCast fetches user-supplied URLs with Python, ffprobe and ffmpeg. | **Reduced.** Only `http://` and `https://` links or existing local files are accepted, so ffmpeg pseudo-protocols (`concat:`, `file:`, …) can't be passed in. Fetching a link you open is the app's purpose, and every API call now needs the token. |

### Lower risk / informational

| # | Observation | Status |
|---|---|---|
| L1 | `subprocess` is always called with argument lists (`shell=False`). | No change needed. |
| L2 | `install.sh` used an unquoted `$PM $need`. | **Fixed.** Bash arrays, quoted. |
| L3 | `config.json` is `0600` on Linux; Windows relies on profile permissions. | No change. |
| L4 | `browse()` contained a hardcoded, language-specific folder name. | **Fixed.** Uses `xdg-user-dir` on Linux, so translated folder names work for everyone. |

## The fixes in code (1.4.4)

**M1: token always required, DNS-rebinding guard, CORS only for media** (`Handler` in `subcast.py`)
```python
def host_ok(self) -> bool:
    # Only accept requests addressed to an IP address or 'localhost', never a domain name
    host = (self.headers.get("Host") or "").strip().lower()
    ...  # strip port / IPv6 brackets
    if host == "localhost":
        return True
    try:
        ipaddress.ip_address(host); return True
    except ValueError:
        return False

def authorized(self) -> bool:
    key = self.headers.get("X-Key") or (q.get("k") or [""])[0]
    return bool(key) and secrets.compare_digest(key, ST.cfg["token"])

def cors(self):
    if not self.is_media():      # only /m/<session-token>/... for the Chromecast receiver
        return
    self.send_header("Access-Control-Allow-Origin", "*")
```
`do_GET`, `do_POST` and `do_OPTIONS` check `host_ok()` first. SubCast opens its own window with the token (`open_ui`), and a second SubCast start passes files on with the `X-Key` header. Media URLs stay protected by a separate random session token (`ST.sid`), because the Chromecast cannot send headers.

**M2: token out of the address bar** (UI script)
```js
const K = new URLSearchParams(location.search).get('k') || sessionStorage.getItem('k') || '';
if (K) { sessionStorage.setItem('k', K); if (location.search) history.replaceState(null, '', location.pathname) }
```
plus `Referrer-Policy: no-referrer` on every response. To rotate the token: quit SubCast, delete the `token` line in `config.json`, start again.

**M3: browse limited to safe roots**
```python
def browse_roots() -> list:
    roots = [Path.home()]
    if IS_WIN:   # non-system drives
        roots += [Path(f"{d}:\\") for d in string.ascii_uppercase if f"{d}:" != sysdrive and os.path.exists(f"{d}:\\")]
    else:
        roots += [Path(p) for p in ("/media", "/mnt", "/run/media") if os.path.isdir(p)]
    return roots
```
`browse()` resolves the requested path (following symlinks) and falls back to the home folder if it is outside these roots. A path can still be pasted into the text box to open a file elsewhere.

**M4: Windows firewall** (`install.ps1`)
```
netsh advfirewall firewall add rule name="SubCast (Chromecast)" dir=in action=allow protocol=TCP localport=8642-8651 profile=private
netsh advfirewall firewall add rule name="SubCast (discovery)"  dir=in action=allow protocol=UDP localport=5353      profile=private
```
Your home network must be set to *Private* in Windows.

**M5: input validation** (`State.open`)
```python
if is_url(src):
    if urllib.parse.urlsplit(src).scheme.lower() not in ("http", "https"):
        raise RuntimeError("Only http:// and https:// links are supported.")
elif not Path(src).is_file():
    raise RuntimeError("File not found.")
```

**L2: installer quoting** (`install.sh`)
```bash
PM=(sudo apt-get install -y); need=()
add_need ffmpeg
"${PM[@]}" "${need[@]}"
```

## What was tested

The 1.4.4 changes were tested on Linux with SubCast's fake Chromecast (`SUBCAST_FAKE=1`): no key gives 403 (also from localhost), the key gives 200, a domain-name `Host` gives 403, API responses have no CORS header while media URLs do, browsing `/etc` falls back to the home folder, a second start passes a file on with the key, and casting a test video works. Not tested: a real Chromecast with these changes, the phone remote on a real phone, and Windows.

## Checklist before a release

- [ ] No secrets, personal names, paths, device names or local IPs in tracked files, commit messages or the PR (`git grep` for them).
- [ ] No unauthenticated API route added; `/api/ping` is the only one and reveals only the version.
- [ ] CORS headers only on `/m/...` media URLs.
- [ ] `/api/browse` still limited by `browse_roots()`.
- [ ] New log lines with URLs go through the `_Redact` filter.
- [ ] Remote servers are read sequentially, with no request bursts or retry loops.
- [ ] Installers only open ports 8642–8651/TCP and 5353/UDP, Windows with `profile=private`.
- [ ] New dependencies have a GPL-compatible license and are listed in `THIRD-PARTY-NOTICES.md`.
- [ ] Tested in fake mode; README "What was tested" updated honestly.
