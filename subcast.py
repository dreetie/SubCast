#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SubCast - Copyright (C) 2026 dreetie
# SPDX-License-Identifier: GPL-3.0-or-later
# This program comes with ABSOLUTELY NO WARRANTY. See the LICENSE file for details.
"""
SubCast - cast a video (local file or Stremio stream) WITH subtitles
to a Chromecast. Written for Linux and Windows (Windows is untested).

How it works (short):
  * ffprobe checks which codecs the video uses.
  * Can the Chromecast play it as is?  -> the file is served directly
    (fast, fully seekable, 0% CPU).
  * Only the audio is unsupported (DTS, TrueHD, AC3 5.1...)? -> the picture is
    copied 1:1, only the audio is converted to AAC (very light).
  * The picture too (e.g. HEVC on an old Chromecast, 10-bit H.264, PGS
    subtitles that must be burned in)? -> full conversion to H.264.
  * Text subtitles (.srt/.ass/.vtt, external or embedded) are converted to
    WebVTT and sent to the Chromecast as a real subtitle track: the
    Chromecast draws them itself. Size, background and delay can be
    changed live.

Usage:  python subcast.py [video file or stream URL]
"""
from __future__ import annotations

import concurrent.futures
import http.client
import ipaddress
import json
import locale
import logging
import mimetypes
import os
import re
import secrets
import shutil
import socket
import string
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
import zlib
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP = "SubCast"
VERSION = "1.4.5"
BASE_PORT = 8642
IS_WIN = os.name == "nt"
APP_DIR = Path(__file__).resolve().parent

if IS_WIN:
    CFG_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / APP
else:
    CFG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "subcast"
CFG_DIR.mkdir(parents=True, exist_ok=True)

# ----------------------------------------------------------------- logging --
log = logging.getLogger("subcast")
log.setLevel(logging.INFO)


class _Redact(logging.Filter):
    """Mask keys in the log file: stream links from e.g. Torrentio contain your debrid API key
    (TorBox, Real-Debrid...). A log is easily shared, that key should not be."""
    PATS = [
        (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "***"),
        (re.compile(r"\b(?=[A-Za-z0-9_\-]*[a-z0-9])[A-Za-z0-9_\-]{24,}\b"), "***"),   # long tokens/hashes (not ALL_CAPS words)
        (re.compile(r"([?&](?:[^=&\s]*(?:key|token|auth|pass|secret|sig)[^=&\s]*)=)[^&\s\"']+", re.I), r"\1***"),
    ]

    @classmethod
    def clean(cls, text: str) -> str:
        for rx, rep in cls.PATS:
            text = rx.sub(rep, text)
        return text

    def filter(self, record):
        try:
            record.msg = self.clean(record.getMessage())
            record.args = ()
        except Exception:
            pass
        return True


log.addFilter(_Redact())
LOG_FILE = CFG_DIR / "subcast.log"


def start_file_log():
    """Only the running SubCast server writes the log file. Helper processes (a second start that
    passes a video on, the native file picker) must not open it: truncating a file that another
    process is still writing to fills it with NUL bytes."""
    fh = logging.FileHandler(LOG_FILE, mode="w", encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(fh)

if sys.stderr is not None:  # pythonw.exe has no console
    _sh = logging.StreamHandler()
    _sh.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(_sh)

FAKE = os.environ.get("SUBCAST_FAKE") == "1"  # test mode without a real Chromecast
RECENT_MAX = 3      # how many earlier videos/streams the start screen lists

try:
    import pychromecast  # type: ignore
    import zeroconf  # type: ignore
    from pychromecast.discovery import CastBrowser, SimpleCastListener  # type: ignore
except ImportError:  # pragma: no cover
    pychromecast = None

try:   # names for the Chromecast's detailed error codes (only used in the log)
    from pychromecast.controllers.media import MEDIA_PLAYER_ERROR_CODES as CAST_ERRORS  # type: ignore
except Exception:  # pragma: no cover
    CAST_ERRORS = {}

POPEN_KW = {"creationflags": subprocess.CREATE_NO_WINDOW} if IS_WIN else {}

VIDEO_EXT = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".webm", ".ts", ".m2ts", ".wmv",
             ".flv", ".mpg", ".mpeg", ".3gp", ".ogv", ".divx", ".vob"}
SUB_EXT = {".srt", ".vtt", ".ass", ".ssa", ".sub", ".smi", ".txt"}
BITMAP_SUBS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub", "dvb_teletext"}
LANGS = {
    "nl": "Dutch", "nld": "Dutch", "dut": "Dutch",
    "en": "English", "eng": "English", "fr": "French", "fre": "French", "fra": "French",
    "de": "German", "ger": "German", "deu": "German", "es": "Spanish", "spa": "Spanish",
    "it": "Italian", "ita": "Italian", "pt": "Portuguese", "por": "Portuguese",
    "pl": "Polish", "pol": "Polish", "tr": "Turkish", "tur": "Turkish", "ar": "Arabic",
    "ara": "Arabic", "ru": "Russian", "rus": "Russian", "ja": "Japanese", "jpn": "Japanese",
    "sv": "Swedish", "swe": "Swedish", "da": "Danish", "dan": "Danish", "no": "Norwegian",
    "nor": "Norwegian", "fi": "Finnish", "fin": "Finnish", "und": "Unknown", "pob": "Portuguese (BR)",
    "ell": "Greek", "gre": "Greek", "hrv": "Croatian", "ron": "Romanian", "rum": "Romanian",
    "hun": "Hungarian", "ces": "Czech", "cze": "Czech", "heb": "Hebrew", "bul": "Bulgarian",
    "srp": "Serbian", "slv": "Slovenian", "slk": "Slovak", "vie": "Vietnamese", "ind": "Indonesian",
    "zho": "Chinese", "chi": "Chinese", "kor": "Korean", "tha": "Thai", "est": "Estonian",
    "lav": "Latvian", "lit": "Lithuanian", "ukr": "Ukrainian", "per": "Persian", "fas": "Persian",
}


# ================================================================== config ==
class Config:
    DEFAULTS = {
        "token": None, "device": None, "hosts": [], "compat": False,
        "sub_scale": 1.0, "sub_bg": False, "recent": [], "resume": {},
        "app_window": True, "sub_langs": None,   # None = system language, then English
        "stremio_auth": None, "stremio_user": None, "stremio_push": True,
        "hls_h264_devices": [],   # Chromecasts that cannot play HEVC via HLS (learned automatically)
    }

    def __init__(self):
        self.path = CFG_DIR / "config.json"
        self.lock = threading.Lock()
        self.data = dict(self.DEFAULTS)
        try:
            self.data.update(json.loads(self.path.read_text("utf-8")))
        except Exception:
            pass
        if not self.data.get("token"):
            self.data["token"] = secrets.token_urlsafe(12)
            self.save()

    def __getitem__(self, k):
        v = self.data.get(k, self.DEFAULTS.get(k))
        if k == "sub_langs" and not v:
            return system_sub_langs()
        return v

    def __setitem__(self, k, v):
        self.data[k] = v
        self.save()

    def save(self):
        with self.lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=1, ensure_ascii=False), "utf-8")
            if not IS_WIN:
                os.chmod(tmp, 0o600)   # contains the Stremio session key
            os.replace(tmp, self.path)


# ================================================================== ffmpeg ==
def find_tool(name: str) -> str | None:
    exe = name + (".exe" if IS_WIN else "")
    p = shutil.which(name)
    if p:
        return p
    cands = [APP_DIR / "ffmpeg" / "bin" / exe, APP_DIR / "ffmpeg" / exe, APP_DIR / exe]
    if IS_WIN:
        la = Path(os.environ.get("LOCALAPPDATA", ""))
        cands.append(la / "Microsoft" / "WinGet" / "Links" / exe)
        cands += [Path(x) for x in sorted((la / "Microsoft" / "WinGet" / "Packages").glob(f"*FFmpeg*/**/bin/{exe}"))]
        cands += [Path(r"C:\ffmpeg\bin") / exe, Path(r"C:\Program Files\ffmpeg\bin") / exe]
        cands += [Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "chocolatey" / "bin" / exe]
        cands += [Path.home() / "scoop" / "shims" / exe]
    for c in cands:
        if c.is_file():
            return str(c)
    return None


FFMPEG = find_tool("ffmpeg")
FFPROBE = find_tool("ffprobe")


def run(cmd, timeout=None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, **POPEN_KW)


_caps_cache: dict = {}
_caps_lock = threading.Lock()


def ffmpeg_caps() -> dict:
    """Which encoder/filters this ffmpeg has (tested once, then cached)."""
    with _caps_lock:
        if not _caps_cache:
            _detect_caps()
    return _caps_cache


def _detect_caps():
    enc = "libx264"
    try:
        encoders = run([FFMPEG, "-hide_banner", "-encoders"], 20).stdout.decode("utf-8", "replace")
        for hw in ("h264_nvenc", "h264_qsv", "h264_amf", "h264_videotoolbox"):
            if hw not in encoders:
                continue
            r = run([FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                     "color=black:s=1280x720:d=0.3", "-pix_fmt", "yuv420p", "-c:v", hw, "-f", "null", "-"], 20)
            if r.returncode == 0:
                enc = hw
                break
        filters = run([FFMPEG, "-hide_banner", "-filters"], 20).stdout.decode("utf-8", "replace")
        # HDR/Dolby Vision metadata that must not end up in a tone-mapped SDR H.264 stream
        sd_help = run([FFMPEG, "-hide_banner", "-h", "filter=sidedata"], 20).stdout.decode("utf-8", "replace")
        hdr_sd = [t for t in ("MASTERING_DISPLAY_METADATA", "CONTENT_LIGHT_LEVEL", "DYNAMIC_HDR_PLUS",
                              "DYNAMIC_HDR_VIVID", "DOVI_RPU_BUFFER", "DOVI_METADATA", "AMBIENT_VIEWING_ENVIRONMENT")
                  if re.search(rf"\b{t}\b", sd_help)]
        ver = run([FFMPEG, "-hide_banner", "-version"], 20).stdout.decode("utf-8", "replace").split("\n")[0]
        _caps_cache.update(encoder=enc, zscale=" zscale " in filters, tonemap=" tonemap " in filters,
                           hdr_sidedata=hdr_sd, version=ver.replace("ffmpeg version ", "").split(" ")[0])
    except Exception as e:
        log.warning("ffmpeg caps: %s", e)
        _caps_cache.update(encoder="libx264", zscale=False, tonemap=False, hdr_sidedata=[], version="?")
    log.info("ffmpeg %s: encoder=%s zscale=%s", _caps_cache.get("version", "?"), _caps_cache["encoder"],
             _caps_cache["zscale"])


def encoder_args(enc: str) -> list:
    common = ["-g", "48", "-keyint_min", "24", "-maxrate", "15M", "-bufsize", "30M"]
    if enc == "h264_nvenc":
        return ["-c:v", enc, "-preset", "p4", "-rc", "vbr", "-cq", "23", "-b:v", "0", "-profile:v", "high",
                "-forced-idr", "1"] + common
    if enc == "h264_qsv":
        # forced_idr: forced keyframes must be real IDR frames, otherwise the MP4/HLS muxer can't cut
        # there and one fragment (= one HLS segment) can grow to tens of seconds and many megabytes.
        return ["-c:v", enc, "-preset", "faster", "-global_quality", "23", "-profile:v", "high",
                "-forced_idr", "1"] + common
    if enc == "h264_amf":
        return ["-c:v", enc, "-quality", "speed", "-rc", "cqp", "-qp_i", "21", "-qp_p", "23", "-profile:v", "high"] + common
    if enc == "h264_videotoolbox":
        return ["-c:v", enc, "-q:v", "60", "-profile:v", "high"] + common
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-profile:v", "high",
            "-level", "4.1", "-tune", "film"] + common


def fit_1080p(w: int, h: int) -> tuple:
    """Size after scaling to fit inside 1920x1080, sides a multiple of 16 (same rule as the scale filter)."""
    if w * 9 > h * 16:
        return 1920, max(16, int(1920 * h / w / 16) * 16)
    return max(16, int(1080 * w / h / 16) * 16), 1080


def is_url(src: str) -> bool:
    return bool(re.match(r"^[a-z][a-z0-9+.-]*://", src, re.I))


# A Stremio link from Torrentio etc. is a "resolve" link: on EVERY request the add-on asks your
# debrid service (TorBox, Real-Debrid...) for a new download link. Do that too often and the
# service blocks you for a while (in Stremio too). So we resolve the link once and then use the
# direct download link for everything (ffprobe, ffmpeg, subtitles).
_RESOLVED: dict = {}
_RESOLVE_LOCK = threading.Lock()
TORRENTIO_ERRORS = {
    "limit": "your debrid service reports that a limit was reached (too many requests or downloads). Wait a while and try again.",
    "access": "your debrid service refuses access (key or subscription?).",
    "infringement": "your debrid service blocks this torrent.",
    "rar": "this release is inside a RAR archive and cannot be streamed.",
    "unavailable": "this release is not available at your debrid service.",
    "failed": "your debrid service could not prepare this release.",
}


def host_of(url: str) -> str:
    return urllib.parse.urlsplit(url).hostname or "?"


def is_internet_url(url: str) -> bool:
    """True for a server on the internet (debrid CDN...); False for this PC or the home network
    (e.g. Stremio's own streaming server on 127.0.0.1:11470)."""
    import ipaddress
    if os.environ.get("SUBCAST_TEST_INTERNET"):   # tests: treat every URL as an online stream
        return True
    h = (urllib.parse.urlsplit(url).hostname or "").lower()
    if not h or h == "localhost" or h.endswith((".local", ".lan", ".home")):
        return False
    try:
        ip = ipaddress.ip_address(h)
        return not (ip.is_private or ip.is_loopback or ip.is_link_local)
    except ValueError:
        return True



def resolve_stream(src: str, fresh: bool = False) -> str:
    """Follow the redirects once and remember the real download link (3 hours)."""
    if not src.lower().startswith(("http://", "https://")):
        return src
    with _RESOLVE_LOCK:
        c = _RESOLVED.get(src)
        if c and not fresh and time.time() - c[1] < 3 * 3600:
            return c[0]
        req = urllib.request.Request(src, headers={"User-Agent": UA, "Range": "bytes=0-0"})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                final = r.geturl()
                r.read(1)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"The stream server ({host_of(e.geturl() or src)}) answers with error {e.code}. "
                               "Does the link still work in Stremio? If not: wait a few minutes.")
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise RuntimeError(f"Cannot reach the stream server ({reason}). Does the link still work in Stremio? "
                               "If not: your debrid service is probably blocking you for a while; wait a few minutes.")
        m = re.search(r"/videos/([A-Za-z_]+)", urllib.parse.urlsplit(final).path)
        if m and "/videos/" not in urllib.parse.urlsplit(src).path:
            name = m.group(1).lower()
            why = next((v for k, v in TORRENTIO_ERRORS.items() if k in name), None)
            if why or "strem" in host_of(final):
                raise RuntimeError("Torrentio: " + (why or f"foutmelding '{name}'."))
        if final != src:
            log.info("stream link resolved: %s -> %s (this link is reused)", host_of(src), host_of(final))
        _RESOLVED[src] = (final, time.time())
        return final


def norm_lang(code: str | None) -> str | None:
    if not code:
        return None
    c = code.lower()
    return {"nld": "nl", "dut": "nl", "eng": "en", "fre": "fr", "fra": "fr", "ger": "de",
            "deu": "de", "spa": "es", "ita": "it", "por": "pt", "pob": "pt", "pol": "pl", "tur": "tr",
            "ara": "ar", "rus": "ru", "jpn": "ja", "swe": "sv", "dan": "da", "nor": "no", "fin": "fi",
            "ell": "el", "gre": "el", "hrv": "hr", "ron": "ro", "rum": "ro", "hun": "hu", "ces": "cs",
            "cze": "cs", "heb": "he", "bul": "bg", "zho": "zh", "chi": "zh", "kor": "ko", "ukr": "uk"}.get(c, c)


# Language names as they may appear in a subtitle file name ("movie.english.srt", "movie.deutsch.srt").
LANG_WORDS = {name.lower().split(" ")[0]: norm_lang(code) for code, name in LANGS.items() if code != "und"}
LANG_WORDS.update({"francais": "fr", "français": "fr", "deutsch": "de", "espanol": "es", "español": "es",
                   "italiano": "it", "portugues": "pt", "português": "pt", "nederlands": "nl", "polski": "pl",
                   "svenska": "sv", "dansk": "da", "norsk": "no", "suomi": "fi", "turkce": "tr", "türkçe": "tr"})


def parse_lang_list(text) -> list:
    """'en, French; de' -> ['en', 'fr', 'de']. Accepts ISO codes (2 or 3 letters) and language names."""
    items = text if isinstance(text, list) else re.split(r"[\s,;/]+", str(text or ""))
    out = []
    for it in items:
        t = str(it).strip().lower()
        if not t:
            continue
        code = LANG_WORDS.get(t) or (norm_lang(t) if re.fullmatch(r"[a-z]{2,3}", t) else None)
        if not code:
            raise RuntimeError(f"Unknown language: {it}. Use codes like en, fr, de or names like English.")
        if code not in out:
            out.append(code)
    return out


def system_sub_langs() -> list:
    """Default subtitle preference: the language of this computer, then English."""
    code = None
    try:
        if IS_WIN:
            import ctypes
            buf = ctypes.create_unicode_buffer(85)
            if ctypes.windll.kernel32.GetUserDefaultLocaleName(buf, 85):
                code = buf.value
        else:
            for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
                if os.environ.get(var):
                    code = os.environ[var]
                    break
        code = code or (locale.getlocale()[0] or "")
    except Exception:
        code = ""
    code = re.split(r"[_\-.@]", code or "")[0].lower()
    if code in ("c", "posix") or not re.fullmatch(r"[a-z]{2,3}", code):
        code = ""
    return [c for c in dict.fromkeys([norm_lang(code), "en"]) if c]


# ====================================================== online (Stremio) ==
CINEMETA = "https://v3-cinemeta.strem.io"
OPENSUBS = "https://opensubtitles-v3.strem.io"   # the same subtitle source as in Stremio
JUNK_RE = re.compile(r"\b(2160p|1080p|720p|576p|480p|4k|uhd|web[ -]?dl|web[ -]?rip|webrip|web|bluray|blu[ -]?ray|brrip|bdrip|"
                     r"hdrip|dvdrip|hdtv|x264|x265|h ?264|h ?265|hevc|avc|hdr10?|dv|remux|proper|repack|multi|dual|"
                     r"subs?|eng|nl|ita|ita eng|fr|french|ger|german|spa|extended|unrated|imax|10bit|aac|ac3|dts|ddp?5 1|atmos)\b", re.I)


def http_get(url: str, timeout=20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": f"{APP}/{VERSION}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def guess_query(name: str) -> dict:
    """'The.Office.S02E05.1080p.WEB.x264' -> {'query': 'The Office', 'season': 2, 'episode': 5}"""
    n = re.sub(r"\.(mkv|mp4|m4v|avi|mov|webm|ts|wmv)$", "", name or "", flags=re.I)
    n = re.sub(r"[._]+", " ", n)
    n = re.sub(r"^\s*[\[(][^\])]*[\])]\s*", "", n)  # [Groep] vooraan
    cut = len(n)
    season = episode = None
    se = re.search(r"\b[Ss](\d{1,2})\s?[Ee](\d{1,3})\b", n) or re.search(r"\b(\d{1,2})x(\d{2})\b", n)
    if se:
        season, episode = int(se.group(1)), int(se.group(2))
        cut = min(cut, se.start())
    years = [y for y in re.finditer(r"\b(19[2-9]\d|20[0-4]\d)\b", n) if y.start() > 0]
    y = years[-1] if years else None
    year = None
    if y:
        year = y.group(1)
        cut = min(cut, y.start())
    j = JUNK_RE.search(n)
    if j and j.start() > 0:
        cut = min(cut, j.start())
    q = re.sub(r"[\[(].*?[\])]", "", n[:cut]).strip(" -([{")
    return {"query": q or n.strip(), "season": season, "episode": episode, "year": year}


def name_tokens(s: str) -> set:
    return {t for t in re.split(r"[^a-z0-9]+", (s or "").lower()) if len(t) > 1}


def online_search(query: str, season=None, episode=None) -> list:
    types = ["series", "movie"] if season else ["movie", "series"]
    out = []
    for t in types:
        try:
            data = json.loads(http_get(f"{CINEMETA}/catalog/{t}/top/search={urllib.parse.quote(query)}.json", 15))
        except Exception as e:
            log.warning("cinemeta %s: %s", t, e)
            continue
        for m in data.get("metas", [])[:8]:
            if str(m.get("id", "")).startswith("tt"):
                out.append({"id": m["id"], "type": t, "name": m.get("name", ""), "year": m.get("releaseInfo", ""),
                            "poster": m.get("poster", "")})
    if not out:
        raise RuntimeError("Nothing found. Try a shorter title (without year or quality).")
    return out


def online_subs(imdb: str, typ: str, season, episode, ref_name: str, prefs: list) -> list:
    if not re.fullmatch(r"tt\d+", imdb or ""):
        raise RuntimeError("Invalid title.")
    vid = imdb
    if typ == "series":
        if not season or not episode:
            raise RuntimeError("Fill in season and episode for a series.")
        vid = f"{imdb}:{int(season)}:{int(episode)}"
    data = json.loads(http_get(f"{OPENSUBS}/subtitles/{typ}/{vid}.json", 20))
    order = []
    for p in prefs:
        n = norm_lang(p)
        if n not in order:
            order.append(n)
    ref = name_tokens(ref_name)
    rows = []
    for x in data.get("subtitles", []):
        url = x.get("url", "")
        if not url.startswith("http"):
            continue
        rel = x.get("movieReleaseName") or x.get("subtitleFileName") or ""
        lang = norm_lang(x.get("lang"))
        rank = order.index(lang) if lang in order else 50
        match = len(ref & name_tokens(rel + " " + (x.get("subtitleFileName") or "")))
        rows.append({"url": url, "lang": lang, "rank": rank, "match": match,
                     "label": f"{lang_label(x.get('lang')) or x.get('lang')} · {rel or 'subtitle'}"})
    rows.sort(key=lambda r: (r["rank"], -r["match"]))
    if rows and rows[0]["rank"] < 50:
        rows[0]["best"] = True
    return rows[:150]


def stremio_stream_name(url: str) -> str | None:
    """Ask Stremio's streaming server what the file of a torrent stream is called."""
    u = urllib.parse.urlparse(url)
    m = re.match(r"^/([0-9a-fA-F]{40})/(\d+)", u.path)
    if not m:
        return None
    for path in (f"/{m.group(1)}/{m.group(2)}/stats.json", f"/{m.group(1)}/stats.json"):
        try:
            d = json.loads(http_get(f"{u.scheme}://{u.netloc}{path}", 5))
            name = d.get("streamName")
            if not name and isinstance(d.get("files"), list):
                files = d["files"]
                idx = int(m.group(2))
                if 0 <= idx < len(files):
                    name = files[idx].get("name") or files[idx].get("path")
            name = name or d.get("name")
            if name:
                return Path(str(name).replace("\\", "/")).name
        except Exception:
            continue
    return None


def lang_label(code: str | None) -> str:
    if not code:
        return ""
    return LANGS.get(code.lower(), code)


# =============================================================== subtitles ==
TS_RE = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{1,2})[,.](\d{1,3})")


def parse_ts(s: str) -> float:
    m = TS_RE.search(s)
    if not m:
        raise ValueError(s)
    h, mi, se, ms = m.groups()
    return int(h or 0) * 3600 + int(mi) * 60 + int(se) + int(ms.ljust(3, "0")) / 1000


def fmt_ts(t: float) -> str:
    t = max(0.0, t)
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def decode_text(raw: bytes) -> str:
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16")
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def clean_cue_text(t: str) -> str:
    t = re.sub(r"\{[^}]*\}", "", t)               # ASS-tags {\an8} {\i1}
    t = t.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
    t = re.sub(r"<(?!/?[ibu]>)[^>]*>", "", t, flags=re.I)  # <font ...> enz.
    t = re.sub(r"&(?!(?:[a-z]+|#\d+);)", "&amp;", t, flags=re.I)
    lines = [ln.strip() for ln in t.replace("\r", "").split("\n")]
    return "\n".join(ln for ln in lines if ln)


def parse_srt_vtt(text: str) -> list:
    """Parse SRT or WebVTT into a list (start, end, text)."""
    cues = []
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    for block in re.split(r"\n\s*\n", text):
        lines = block.strip("\n").split("\n")
        for i, ln in enumerate(lines):
            if "-->" in ln:
                a, b = ln.split("-->", 1)
                try:
                    s, e = parse_ts(a), parse_ts(b.strip().split(" ")[0])
                except ValueError:
                    break
                body = clean_cue_text("\n".join(lines[i + 1:]))
                if body and e > s:
                    cues.append((s, e, body))
                break
    cues.sort(key=lambda c: c[0])
    return cues


def ffmpeg_to_vtt(args: list, timeout=900) -> list:
    r = run([FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin"] + args + ["-f", "webvtt", "pipe:1"], timeout)
    if r.returncode != 0 and not r.stdout:
        raise RuntimeError(r.stderr.decode("utf-8", "replace")[-400:] or "ffmpeg error")
    return parse_srt_vtt(r.stdout.decode("utf-8", "replace"))


def load_sub_file(path: str) -> list:
    ext = Path(path).suffix.lower()
    if ext in (".srt", ".vtt", ".txt"):
        cues = parse_srt_vtt(decode_text(Path(path).read_bytes()))
        if cues:
            return cues
    # .ass/.ssa/.sub/.smi (or odd srt): let ffmpeg convert it, with the right character set
    raw = Path(path).read_bytes()
    charenc = []
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        charenc = ["-sub_charenc", "CP1252"]
    return ffmpeg_to_vtt(charenc + ["-i", path])


def render_vtt(cues: list, shift: float, ratio: float = 1.0) -> str:
    """WebVTT with every line moved: new time = time * ratio + shift (ratio corrects a speed/fps mismatch)."""
    out = ["WEBVTT", ""]
    for s, e, t in cues:
        s2, e2 = s * ratio + shift, e * ratio + shift
        if e2 <= 0.05:
            continue
        out += [f"{fmt_ts(max(0.0, s2))} --> {fmt_ts(e2)}", t, ""]
    return "\n".join(out) + "\n"


def guess_lang_from_name(name: str) -> str | None:
    for tok in reversed(re.split(r"[._\-\s\[\]()]+", name.lower())):
        if tok in LANGS and tok != "und":
            return tok
        if tok in LANG_WORDS:
            return LANG_WORDS[tok]
    return None


def find_external_subs(video: Path) -> list:
    stem = video.stem.lower()
    found = []
    dirs = [video.parent]
    for sub in ("Subs", "subs", "Subtitles", "subtitles", "Sub", "sub"):
        d = video.parent / sub
        if d.is_dir():
            dirs.append(d)
            if (d / video.stem).is_dir():
                dirs.append(d / video.stem)
    try:
        only_video = sum(1 for f in video.parent.iterdir() if f.suffix.lower() in VIDEO_EXT) <= 1
    except OSError:
        only_video = False
    seen = set()
    for d in dirs:
        try:
            entries = list(d.iterdir())
        except OSError:
            continue
        in_subdir = d != video.parent
        for f in sorted(entries):
            if f.suffix.lower() not in SUB_EXT or not f.is_file():
                continue
            if f.suffix.lower() == ".txt" and not f.name.lower().startswith(stem):
                continue
            if not f.stem.lower().startswith(stem) and not (in_subdir and only_video):
                continue
            if str(f) in seen:
                continue
            seen.add(str(f))
            found.append(f)
    return found


# ======================================================= fast MKV subtitles ==
# Subtitles are spread over the whole MKV file. Luckily mkvmerge and ffmpeg write an index
# entry ("Cue") with the exact byte position for EVERY subtitle line. So we read only the index
# and then the few hundred small subtitle blocks, instead of the whole (often 10-60 GB) film.
# Only used for local files and servers on the home network: for online streams those hundreds
# of requests get you blocked by your debrid service (see HlsProducer for those).
UA = f"{APP}/{VERSION}"


class RangeReader:
    """Read arbitrary pieces from a local file or an HTTP(S) URL."""

    def __init__(self, src: str):
        self.src = src
        self.local = not is_url(src)
        self.tl = threading.local()
        self.handles = []
        self.requests = 0
        self.size = None
        self.url_mode = not self.local
        if self.local:
            self.size = os.path.getsize(src)
            return
        req = urllib.request.Request(src, headers={"User-Agent": UA, "Range": "bytes=0-0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            if r.status != 206:
                raise RuntimeError("server does not support Range requests")
            self.url = r.geturl()  # after redirects (Torrentio -> debrid server)
            m = re.search(r"/(\d+)\s*$", r.headers.get("Content-Range", ""))
            self.size = int(m.group(1)) if m else None
        self.u = urllib.parse.urlsplit(self.url)
        proxies = urllib.request.getproxies()
        self.use_urllib = bool(proxies.get(self.u.scheme)) and not urllib.request.proxy_bypass(self.u.hostname or "")

    def read(self, off: int, n: int) -> bytes:
        self.requests += 1
        if self.local:
            f = getattr(self.tl, "f", None)
            if f is None:
                f = self.tl.f = open(self.src, "rb")
                self.handles.append(f)
            f.seek(off)
            return f.read(n)
        hdr = {"User-Agent": UA, "Range": f"bytes={off}-{off + n - 1}"}
        for attempt in range(4):
            try:
                if self.use_urllib:
                    with urllib.request.urlopen(urllib.request.Request(self.url, headers=hdr), timeout=30) as r:
                        return r.read()
                c = getattr(self.tl, "c", None)
                if c is None:   # one keep-alive connection per thread
                    cls = http.client.HTTPSConnection if self.u.scheme == "https" else http.client.HTTPConnection
                    c = self.tl.c = cls(self.u.netloc, timeout=30)
                    self.handles.append(c)
                c.request("GET", self.u.path + ("?" + self.u.query if self.u.query else ""), headers=hdr)
                r = c.getresponse()
                data = r.read()
                if r.will_close:
                    c.close()
                    self.tl.c = None
                if r.status == 200:      # server ignored Range
                    return data[off:off + n]
                if r.status in (401, 403, 429, 503):
                    raise PermissionError(f"server refuses (HTTP {r.status})")
                if r.status != 206:
                    raise RuntimeError(f"HTTP {r.status}")
                return data
            except (PermissionError, ConnectionRefusedError):
                raise                      # server refuses: do not keep insisting
            except Exception:
                try:
                    getattr(self.tl, "c", None) and self.tl.c.close()
                except Exception:
                    pass
                self.tl.c = None
                if attempt == 3:
                    raise
                time.sleep(0.5 * (attempt + 1))

    def close(self):
        for h in self.handles:
            try:
                h.close()
            except Exception:
                pass


def _vint(buf: bytes, pos: int, keep_marker=False):
    b = buf[pos]
    if b == 0:
        raise ValueError("invalid EBML")
    ln, mask = 1, 0x80
    while not (b & mask):
        mask >>= 1
        ln += 1
    val = b if keep_marker else (b & (mask - 1))
    for i in range(1, ln):
        val = (val << 8) | buf[pos + i]
    unknown = (not keep_marker) and val == (1 << (7 * ln)) - 1
    return val, ln, unknown


def _children(buf: bytes, start: int, end: int):
    """(id, element_start, data_start, size) of all elements in buf[start:end]."""
    pos = start
    while pos < end:
        try:
            eid, l1, _ = _vint(buf, pos, True)
            size, l2, unk = _vint(buf, pos + l1)
        except (IndexError, ValueError):
            return
        ds = pos + l1 + l2
        yield eid, pos, ds, (None if unk else size)
        if unk:
            return
        pos = ds + size


def _uint(b: bytes) -> int:
    return int.from_bytes(b, "big") if b else 0


def mkv_fast_subs(src: str, sub_order: int, progress=None, cancelled=lambda: False) -> list:
    """Get subtitle track no. sub_order (0 = first subtitle track) from an MKV via its index."""
    rd = RangeReader(src)
    t0 = time.time()
    try:
        head = rd.read(0, 64)
        eid, l1, _ = _vint(head, 0, True)
        if eid != 0x1A45DFA3:
            raise RuntimeError("not an MKV")
        sz, l2, _ = _vint(head, l1)
        p = l1 + l2 + sz
        sh = rd.read(p, 16)
        eid, l1, _ = _vint(sh, 0, True)
        if eid != 0x18538067:
            raise RuntimeError("no Segment")
        _, l2, _ = _vint(sh, l1)
        seg = p + l1 + l2

        def read_el(pos, limit=96 << 20):
            h = rd.read(pos, 16)
            e, a, _ = _vint(h, 0, True)
            n, b, unk = _vint(h, a)
            if unk or n > limit:
                raise RuntimeError("element too large")
            return e, rd.read(pos + a + b, n)

        # Find top-level elements: first at the start of the file, then via SeekHead(s)
        where = {}
        first = rd.read(seg, 512 * 1024)
        seekheads = []
        for e, es, ds, n in _children(first, 0, len(first)):
            if e == 0x1F43B675:   # Cluster: the film itself starts here
                break
            where.setdefault(e, seg + es)
            if e == 0x114D9B74 and n is not None and ds + n <= len(first):
                seekheads.append(first[ds:ds + n])
        done_sh = set()
        while seekheads:
            shb = seekheads.pop()
            for e, _, ds, n in _children(shb, 0, len(shb)):
                if e != 0x4DBB:
                    continue
                sid = spos = None
                for e2, _, d2, n2 in _children(shb, ds, ds + n):
                    if e2 == 0x53AB:
                        sid = _uint(shb[d2:d2 + n2])
                    elif e2 == 0x53AC:
                        spos = _uint(shb[d2:d2 + n2])
                if sid is None or spos is None:
                    continue
                if sid == 0x114D9B74 and spos not in done_sh:   # second SeekHead
                    done_sh.add(spos)
                    try:
                        seekheads.append(read_el(seg + spos, 4 << 20)[1])
                    except Exception:
                        pass
                else:
                    where.setdefault(sid, seg + spos)
        for need in (0x1654AE6B, 0x1C53BB6B):
            if need not in where:
                raise RuntimeError("no index (Cues) in this file")

        scale = 1000000
        if 0x1549A966 in where:
            _, info = read_el(where[0x1549A966])
            for e, _, ds, n in _children(info, 0, len(info)):
                if e == 0x2AD7B1:
                    scale = _uint(info[ds:ds + n]) or scale

        _, tracks = read_el(where[0x1654AE6B])
        subs = []
        for e, _, ds, n in _children(tracks, 0, len(tracks)):
            if e != 0xAE:
                continue
            t = {"num": None, "type": None, "codec": "", "comp": None, "strip": b""}
            for e2, _, d2, n2 in _children(tracks, ds, ds + n):
                v = tracks[d2:d2 + n2]
                if e2 == 0xD7:
                    t["num"] = _uint(v)
                elif e2 == 0x83:
                    t["type"] = _uint(v)
                elif e2 == 0x86:
                    t["codec"] = v.decode("ascii", "replace")
                elif e2 == 0x6D80:  # ContentEncodings
                    for e3, _, d3, n3 in _children(tracks, d2, d2 + n2):
                        for e4, _, d4, n4 in _children(tracks, d3, d3 + n3):
                            if e4 == 0x5035:
                                raise RuntimeError("encrypted track")
                            if e4 == 0x5034:  # ContentCompression
                                t["comp"] = 0
                                for e5, _, d5, n5 in _children(tracks, d4, d4 + n4):
                                    if e5 == 0x4254:
                                        t["comp"] = _uint(tracks[d5:d5 + n5])
                                    elif e5 == 0x4255:
                                        t["strip"] = tracks[d5:d5 + n5]
            if t["type"] == 0x11:
                subs.append(t)
        if sub_order >= len(subs):
            raise RuntimeError("subtitle track not found")
        trk = subs[sub_order]
        codec = trk["codec"]
        if not codec.startswith("S_TEXT/"):
            raise RuntimeError(f"not a text subtitle ({codec})")
        if trk["comp"] not in (None, 0, 3):
            raise RuntimeError("unknown compression")

        _, cues = read_el(where[0x1C53BB6B])
        entries, seen = [], set()
        for e, _, ds, n in _children(cues, 0, len(cues)):
            if e != 0xBB:
                continue
            ctime = 0
            poss = []
            for e2, _, d2, n2 in _children(cues, ds, ds + n):
                if e2 == 0xB3:
                    ctime = _uint(cues[d2:d2 + n2])
                elif e2 == 0xB7:
                    tp = {}
                    for e3, _, d3, n3 in _children(cues, d2, d2 + n2):
                        tp[e3] = _uint(cues[d3:d3 + n3])
                    poss.append(tp)
            for tp in poss:
                if tp.get(0xF7) != trk["num"]:
                    continue
                if 0xF0 not in tp or 0xF1 not in tp:
                    raise RuntimeError("index without relative positions")
                k = (tp[0xF1], tp[0xF0])
                if k not in seen:
                    seen.add(k)
                    entries.append((ctime, tp[0xF1], tp[0xF0], tp.get(0xB2)))
        if not entries:
            raise RuntimeError("no index entries for this subtitle track")
        log.info("fast read: %d subtitle lines in the index (%s)", len(entries), codec)

        cl_hdr = {}

        def fetch(ent):
            if cancelled():
                raise RuntimeError("cancelled")
            ctime, cpos, rel, cdur = ent
            cp = seg + cpos
            hl = cl_hdr.get(cp)
            if hl is None:
                # A cluster header is 5..12 bytes: read from the smallest possible position at once
                # and recognise the block itself (saves one request per line).
                raw = rd.read(cp + 5 + rel, 4096 + 7)
                for cand in (12, 8, 9, 10, 11, 7, 6, 5):
                    o = cand - 5
                    try:
                        e, a, _ = _vint(raw, o, True)
                        n, b, _ = _vint(raw, o + a)
                        if e == 0xA3:
                            blk_at = o + a + b
                        elif e == 0xA0:
                            e2, a2, _ = _vint(raw, o + a + b, True)
                            _, b2, _ = _vint(raw, o + a + b + a2)
                            if e2 != 0xA1:
                                continue
                            blk_at = o + a + b + a2 + b2
                        else:
                            continue
                        if _vint(raw, blk_at)[0] == trk["num"] and n < (1 << 20):
                            hl = cand
                            break
                    except (IndexError, ValueError):
                        continue
                if hl is None:
                    h = rd.read(cp, 16)
                    e, a, _ = _vint(h, 0, True)
                    if e != 0x1F43B675:
                        raise RuntimeError("index does not point to a cluster")
                    _, b, _ = _vint(h, a)
                    hl = a + b
                cl_hdr[cp] = hl
                if hl >= 5:
                    buf = raw[hl - 5:]
                else:
                    buf = rd.read(cp + hl + rel, 4096)
            else:
                buf = rd.read(cp + hl + rel, 4096)
            bp = cp + hl + rel
            e, a, _ = _vint(buf, 0, True)
            n, b, _ = _vint(buf, a)
            if a + b + n > len(buf):
                buf += rd.read(bp + len(buf), a + b + n - len(buf))
            block, bdur = None, None
            if e == 0xA3:
                block = buf[a + b:a + b + n]
            elif e == 0xA0:
                for e2, _, d2, n2 in _children(buf, a + b, a + b + n):
                    if e2 == 0xA1:
                        block = buf[d2:d2 + n2]
                    elif e2 == 0x9B:
                        bdur = _uint(buf[d2:d2 + n2])
            if block is None:
                raise RuntimeError("index does not point to a block")
            tn, ln, _ = _vint(block, 0)
            if tn != trk["num"]:
                raise RuntimeError("index points to another track")
            if block[ln + 2] & 0x06:
                raise RuntimeError("lacing not supported")
            payload = block[ln + 3:]
            if trk["comp"] == 0:
                payload = zlib.decompress(payload)
            elif trk["comp"] == 3:
                payload = trk["strip"] + payload
            d = cdur if cdur else bdur
            return ctime * scale / 1e9, (d * scale / 1e9 if d else None), payload

        out = []
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=8 if rd.url_mode else 16)
        try:
            futs = [ex.submit(fetch, e) for e in entries]
            for i, f in enumerate(concurrent.futures.as_completed(futs)):
                out.append(f.result())
                if progress and i % 10 == 0:
                    progress((i + 1) / len(futs))
        finally:
            ex.shutdown(wait=True, cancel_futures=True)   # on an error: no further requests
        out.sort(key=lambda x: x[0])
        cues_out = []
        for i, (st, du, payload) in enumerate(out):
            text = payload.decode("utf-8", "replace")
            if "ASS" in codec or "SSA" in codec:
                parts = text.split(",", 8)
                text = parts[8] if len(parts) == 9 else text
            if not du:
                nxt = out[i + 1][0] if i + 1 < len(out) else st + 4
                du = max(0.5, min(nxt - st, 6))
            body = clean_cue_text(text)
            if body:
                cues_out.append((st, st + du, body))
        log.info("fast read done: %d lines, %d requests, %.1fs", len(cues_out), rd.requests, time.time() - t0)
        return cues_out
    finally:
        rd.close()

# ---- MP4 (YTS etc.): subtitles (mov_text/tx3g or wvtt) via the sample tables in 'moov' ----
def _boxes(buf: bytes, start: int, end: int):
    """(type, data_start, data_end) of all MP4 boxes in buf[start:end]."""
    pos = start
    while pos + 8 <= end:
        size = int.from_bytes(buf[pos:pos + 4], "big")
        typ = buf[pos + 4:pos + 8].decode("latin-1")
        hl = 8
        if size == 1:
            size = int.from_bytes(buf[pos + 8:pos + 16], "big")
            hl = 16
        elif size == 0:
            size = end - pos
        if size < hl or pos + size > end:
            return
        yield typ, pos + hl, pos + size
        pos += size


def _box(buf, start, end, *path):
    for name in path:
        for typ, ds, de in _boxes(buf, start, end):
            if typ == name:
                start, end = ds, de
                break
        else:
            return None
    return start, end


def mp4_fast_subs(src: str, stream_index: int, progress=None, cancelled=lambda: False) -> list:
    """Get text track no. stream_index (ffprobe stream number = trak order) from an MP4
    by reading only the 'moov' index and then the subtitle samples."""
    rd = RangeReader(src)
    t0 = time.time()
    be = lambda b: int.from_bytes(b, "big")
    try:
        # 1. find moov (at the front with 'faststart', otherwise at the very end)
        pos, moov = 0, None
        for _ in range(64):
            h = rd.read(pos, 16)
            if len(h) < 8:
                break
            size, typ, hl = be(h[:4]), h[4:8], 8
            if size == 1:
                size, hl = be(h[8:16]), 16
            elif size == 0:
                if rd.size is None:
                    break
                size = rd.size - pos
            if size < hl:
                break
            if typ == b"moov":
                if size > (200 << 20):
                    raise RuntimeError("moov too large")
                moov = rd.read(pos + hl, size - hl)
                break
            if typ == b"moof":
                raise RuntimeError("fragmented MP4")
            pos += size
        if moov is None:
            raise RuntimeError("no moov found")
        mv = _box(moov, 0, len(moov), "mvhd")
        mvts = 1000
        if mv:
            ver = moov[mv[0]]
            mvts = be(moov[mv[0] + 20:mv[0] + 24]) if ver == 1 else be(moov[mv[0] + 12:mv[0] + 16])
            mvts = mvts or 1000
        traks = [(ds, de) for typ, ds, de in _boxes(moov, 0, len(moov)) if typ == "trak"]
        if stream_index >= len(traks):
            raise RuntimeError("track not found")
        ts, te = traks[stream_index]
        md = _box(moov, ts, te, "mdia", "mdhd")
        ver = moov[md[0]]
        tscale = be(moov[md[0] + 20:md[0] + 24]) if ver == 1 else be(moov[md[0] + 12:md[0] + 16])
        stbl = _box(moov, ts, te, "mdia", "minf", "stbl")
        if not md or not stbl or not tscale:
            raise RuntimeError("incomplete trak")
        sb = dict((typ, (ds, de)) for typ, ds, de in _boxes(moov, *stbl))
        if "stsd" not in sb:
            raise RuntimeError("no stsd")
        fmt = moov[sb["stsd"][0] + 12:sb["stsd"][0] + 16].decode("latin-1")
        if fmt not in ("tx3g", "text", "wvtt"):
            raise RuntimeError(f"not a text track ({fmt})")

        def table(name, entry, extra=0):
            if name not in sb:
                return []
            d0 = sb[name][0]
            n = be(moov[d0 + 4 + extra:d0 + 8 + extra])
            p = d0 + 8 + extra
            return [tuple(be(moov[p + i * entry * 4 + j * 4:p + i * entry * 4 + j * 4 + 4]) for j in range(entry))
                    for i in range(n)]

        stts = table("stts", 2)
        stsc = table("stsc", 3)
        if "co64" in sb:
            d0 = sb["co64"][0]
            n = be(moov[d0 + 4:d0 + 8])
            chunks = [be(moov[d0 + 8 + i * 8:d0 + 16 + i * 8]) for i in range(n)]
        else:
            chunks = [c[0] for c in table("stco", 1)]
        if "stsz" in sb:
            d0 = sb["stsz"][0]
            fixed, n = be(moov[d0 + 4:d0 + 8]), be(moov[d0 + 8:d0 + 12])
            sizes = [fixed] * n if fixed else [be(moov[d0 + 12 + i * 4:d0 + 16 + i * 4]) for i in range(n)]
        else:
            raise RuntimeError("no stsz")
        if not sizes or not chunks or not stsc or not stts:
            raise RuntimeError("empty track")

        # start time: edit list (empty edit = delay, media_time = skip)
        shift = 0.0
        el = _box(moov, ts, te, "edts", "elst")
        if el:
            ver = moov[el[0]]
            n = be(moov[el[0] + 4:el[0] + 8])
            p = el[0] + 8
            for _ in range(n):
                if ver == 1:
                    dur, mt = be(moov[p:p + 8]), int.from_bytes(moov[p + 8:p + 16], "big", signed=True)
                    p += 20
                else:
                    dur, mt = be(moov[p:p + 4]), int.from_bytes(moov[p + 4:p + 8], "big", signed=True)
                    p += 12
                if mt == -1:
                    shift += dur / mvts
                else:
                    shift -= mt / tscale
                    break

        # per sample: file position, size, start, duration
        times = []
        t = 0
        for cnt, delta in stts:
            for _ in range(cnt):
                times.append((t, delta))
                t += delta
        samples, si = [], 0
        for ci, off in enumerate(chunks):
            k = ci + 1
            per = 0
            for first, spc, _ in stsc:
                if first <= k:
                    per = spc
                else:
                    break
            for _ in range(per):
                if si >= len(sizes):
                    break
                sz = sizes[si]
                st, du = times[si] if si < len(times) else (t, 0)
                if sz > 2:   # 2 bytes = empty tx3g sample (pause between lines)
                    samples.append((off, sz, st, du))
                off += sz
                si += 1
        log.info("fast read (MP4): %d subtitle lines in the index (%s)", len(samples), fmt)
        if not samples:
            return []

        # fetch adjacent samples together
        groups = []
        for smp in samples:
            if groups and groups[-1][-1][0] + groups[-1][-1][1] == smp[0] and len(groups[-1]) < 64:
                groups[-1].append(smp)
            else:
                groups.append([smp])

        def fetch(g):
            if cancelled():
                raise RuntimeError("cancelled")
            start = g[0][0]
            data = rd.read(start, g[-1][0] + g[-1][1] - start)
            return [(data[o - start:o - start + sz], st, du) for o, sz, st, du in g]

        def decode(raw):
            if fmt == "wvtt":
                parts = []
                for typ, ds, de in _boxes(raw, 0, len(raw)):
                    if typ == "vttc":
                        pl = _box(raw, ds, de, "payl")
                        if pl:
                            parts.append(raw[pl[0]:pl[1]].decode("utf-8", "replace"))
                return "\n".join(parts)
            n = be(raw[:2])
            txt = raw[2:2 + n]
            if txt.startswith(b"\xfe\xff") or txt.startswith(b"\xff\xfe"):
                return txt.decode("utf-16", "replace")
            text = txt.decode("utf-8", "replace")
            # style records ('styl'): italic/bold/underline per character range
            marks = {}
            for typ, ds, de in _boxes(raw, 2 + n, len(raw)):
                if typ != "styl":
                    continue
                for i in range(be(raw[ds:ds + 2])):
                    r = raw[ds + 2 + i * 12:ds + 14 + i * 12]
                    if len(r) < 12:
                        break
                    a, b, face = be(r[0:2]), be(r[2:4]), r[6]
                    for bit, tag in ((1, "b"), (2, "i"), (4, "u")):
                        if face & bit and a < b:
                            marks.setdefault(a, []).append(f"<{tag}>")
                            marks.setdefault(b, []).insert(0, f"</{tag}>")
            if marks:
                text = "".join("".join(marks.get(i, [])) + ch for i, ch in enumerate(text)) \
                    + "".join(marks.get(len(text), []))
            return text

        out = []
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=8 if rd.url_mode else 16)
        try:
            futs = [ex.submit(fetch, g) for g in groups]
            for i, f in enumerate(concurrent.futures.as_completed(futs)):
                out.extend(f.result())
                if progress and i % 10 == 0:
                    progress((i + 1) / len(futs))
        finally:
            ex.shutdown(wait=True, cancel_futures=True)   # on an error: no further requests
        cues_out = []
        for raw, st, du in sorted(out, key=lambda x: x[1]):
            body = clean_cue_text(decode(raw))
            s = st / tscale + shift
            e = (st + du) / tscale + shift
            if body and e > 0:
                cues_out.append((max(0.0, s), e, body))
        log.info("fast read done: %d lines, %d requests, %.1fs", len(cues_out), rd.requests, time.time() - t0)
        return cues_out
    finally:
        rd.close()



# ===================================================================== media ==
class Media:
    """All info about one source: streams, subtitles, decision how to cast."""

    def __init__(self, src: str):
        self.src = src
        self.url = is_url(src)
        self.input = src          # what ffprobe/ffmpeg read (for streams: the resolved download link)
        self.resolved_at = time.time()
        if self.url:
            self.input = resolve_stream(src)
        self.internet = bool(self.url and (is_internet_url(src) or is_internet_url(self.input)))
        if not self.url:
            p = Path(src)
            if not p.is_file():
                raise RuntimeError(f"File not found: {src}")
            self.src = str(p.resolve())
        args = [FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams"]
        if self.url:
            args += ["-rw_timeout", "20000000"]
        r = run(args + [self.input], 90)
        if r.returncode != 0 and self.url and self.input != src:   # download link expired? once more
            self.input = resolve_stream(src, fresh=True)
            r = run(args + [self.input], 90)
        if r.returncode != 0:
            err = r.stderr.decode("utf-8", "replace").replace(self.input, "(stream)").replace(src, "(stream)")
            hint = ""
            if self.url and re.search(r"refused|timed out|Server returned|403|429|5\d\d", err, re.I):
                hint = (f" The server ({host_of(self.input)}) refuses. Does the same video fail in Stremio too? "
                        "Then your debrid service is blocking you for a while: wait a few minutes.")
            raise RuntimeError("Cannot read the video: " + err.strip()[-300:] + hint)
        info = json.loads(r.stdout or b"{}")
        fmt = info.get("format", {})
        self.format_name = fmt.get("format_name", "")
        self.duration = float(fmt.get("duration") or 0)
        self.bitrate = fmt.get("bit_rate")
        self.start_time = float(fmt.get("start_time") or 0)
        streams = info.get("streams", [])
        self.video = next((s for s in streams if s.get("codec_type") == "video"
                           and not s.get("disposition", {}).get("attached_pic")), None)
        if not self.video:
            raise RuntimeError("No video track found in this source.")
        self.audios = [s for s in streams if s.get("codec_type") == "audio"]
        tags = fmt.get("tags", {}) or {}
        if self.url:
            name = urllib.parse.unquote(urllib.parse.urlparse(self.src).path.rstrip("/").split("/")[-1] or "")
            self.file_name = stremio_stream_name(self.src) or (name if not re.fullmatch(r"\d+", name) else "")
            self.title = (Path(self.file_name).stem if self.file_name else "") or tags.get("title") or "Stream"
        else:
            self.file_name = Path(self.src).name
            self.title = Path(self.src).stem
        self.subs: list = []
        self.cue_locks: dict = {}
        self.procs: list = []
        self.closed = False
        self.key = self.file_name or self.src   # for 'continue watching' (the link can change, the name does not)
        self.stremio = None                      # matching item in your Stremio library
        self.cue_cache: dict = {}
        self.hls_failed = False
        self.hls_h264 = False      # HEVC via HLS failed on this Chromecast: convert to H.264 for HLS
        self.live_cues: dict = {}               # subtitles read along with an HLS stream: id -> {key: cue}
        if not self.url:
            for i, f in enumerate(find_external_subs(Path(self.src))):
                self.add_external(str(f))
        sub_order = -1
        for s in streams:
            if s.get("codec_type") != "subtitle":
                continue
            sub_order += 1
            t = s.get("tags", {}) or {}
            lang = (t.get("language") or "").lower() or None
            bitmap = s.get("codec_name") in BITMAP_SUBS
            label = " - ".join(x for x in [lang_label(lang) or f"Track {s['index']}", t.get("title", "")] if x)
            disp = s.get("disposition", {})
            forced = bool(disp.get("forced")) or "forced" in (t.get("title", "").lower())
            if forced:
                label += " (forced)"
            label += " · embedded" + (" · image (burned in)" if bitmap else "")
            live = bool(self.internet and not bitmap)   # read along with the stream (HLS), see HlsProducer
            self.subs.append({"id": f"s{s['index']}", "kind": "bitmap" if bitmap else "embedded",
                              "index": s["index"], "lang": lang, "label": label, "forced": forced, "order": sub_order,
                              "codec": s.get("codec_name"), "live": live})

    def add_external(self, path: str) -> dict:
        for s in self.subs:
            if s.get("path") == path:
                return s
        name = Path(path).name
        lang = guess_lang_from_name(Path(path).stem)
        label = (lang_label(lang) + " · " if lang else "") + name
        sub = {"id": f"x{len([s for s in self.subs if s['kind'] == 'external'])}", "kind": "external",
               "path": path, "lang": lang, "label": label, "forced": "forced" in name.lower()}
        self.subs.insert(len([s for s in self.subs if s["kind"] == "external"]), sub)
        return sub

    def add_online(self, url: str, label: str, lang: str | None) -> dict:
        for s in self.subs:
            if s.get("url") == url:
                return s
        raw = http_get(url, 30)
        cues = parse_srt_vtt(decode_text(raw))
        if not cues:  # bv. .ass of .sub: via ffmpeg
            fd, tmp = tempfile.mkstemp(suffix=".sub")
            os.write(fd, raw)
            os.close(fd)
            try:
                cues = ffmpeg_to_vtt(["-i", tmp])
            finally:
                os.unlink(tmp)
        if not cues:
            raise RuntimeError("This subtitle file is empty or unreadable. Choose another one.")
        n = len([s for s in self.subs if s["kind"] == "online"])
        sub = {"id": f"o{n}", "kind": "online", "url": url, "lang": lang, "label": "🌐 " + (lang_label(lang) + " · " if lang else "") + label, "forced": False}
        self.cue_cache[sub["id"]] = cues
        self.subs.insert(0, sub)
        return sub

    def close(self):
        self.closed = True
        for p in list(self.procs):
            try:
                p.kill()
            except Exception:
                pass

    def sub_by_id(self, sid):
        return next((s for s in self.subs if s["id"] == sid), None)

    def default_sub(self, prefs: list) -> str | None:
        order = []
        for p in prefs:
            n = norm_lang(p)
            if n not in order:
                order.append(n)

        def score(s):
            sc = 0
            lang = norm_lang(s["lang"])
            if lang in order:
                sc += 100 - order.index(lang) * 30   # 1st choice=100, 2nd=70, ...
            elif s["kind"] == "external" and not s["lang"]:
                sc += 85  # film.srt next to film.mkv: that is simply what you want
            else:
                return -1
            if s["forced"]:
                sc -= 50
            if s["kind"] in ("external", "online"):
                sc += 10
            if s["kind"] == "bitmap":
                sc -= 20
            return sc
        best = max(self.subs, key=score, default=None)
        return best["id"] if best is not None and score(best) > 0 else None

    def default_audio(self) -> int | None:
        if not self.audios:
            return None
        d = next((a for a in self.audios if a.get("disposition", {}).get("default")), self.audios[0])
        return d["index"]

    def audio_by_index(self, idx):
        return next((a for a in self.audios if a["index"] == idx), None)

    # ----------------------------------------------------------------------
    def cues(self, sub: dict, slow_ok: bool = True) -> list:
        lock = self.cue_locks.setdefault(sub["id"], threading.Lock())
        with lock:  # two threads asking for the same track: read it only once
            if sub["id"] in self.cue_cache:
                return self.cue_cache[sub["id"]]
            if sub["kind"] == "external":
                cues = load_sub_file(sub["path"])
            elif sub.get("live"):
                return sorted(self.live_cues.get(sub["id"], {}).values())
            else:
                cues = None
                fast = None if sub.get("fast_failed") else self.fast_reader()
                if fast:
                    sub["progress"] = 0.0
                    try:
                        cues = fast(self.input, sub["order"] if fast is mkv_fast_subs else sub["index"],
                                    lambda f: sub.__setitem__("progress", min(0.99, f)), lambda: self.closed)
                    except Exception as e:
                        sub["fast_failed"] = True
                        log.info("fast read failed (%s) -> reading the whole file", e)
                if cues is None:
                    if not slow_ok:
                        raise LookupError("slow")
                    cues = self._extract_embedded(sub)
                sub["progress"] = 1.0
            log.info("subtitle %s: %d lines", sub["label"], len(cues))
            self.cue_cache[sub["id"]] = cues
            return cues

    def fast_reader(self):
        """Fast reader for embedded text tracks (only the index + the lines themselves)."""
        if "matroska" in self.format_name:
            return mkv_fast_subs
        if "mp4" in self.format_name.split(",") or "mov" in self.format_name.split(","):
            return mp4_fast_subs
        return None

    def _extract_embedded(self, sub: dict) -> list:
        """Read an embedded text track, with progress in sub['progress'] (0..1).
        Subtitles are spread over the whole file, so all of it must be read."""
        fd, tmp = tempfile.mkstemp(suffix=".vtt")
        os.close(fd)
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin"]
        if self.input.lower().startswith(("http://", "https://")):
            cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10"]
        if self.url:
            cmd += ["-rw_timeout", "30000000"]
        cmd += ["-i", self.input, "-map", f"0:{sub['index']}", "-f", "webvtt", "-progress", "pipe:1", "-nostats", "-y", tmp]
        errf = tempfile.TemporaryFile()
        sub["progress"] = 0.0
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf, stdin=subprocess.DEVNULL, **POPEN_KW)
        self.procs.append(p)
        try:
            for line in p.stdout:
                m = re.match(rb"out_time_(?:us|ms)=(\d+)", line)
                if m and self.duration:
                    sub["progress"] = max(sub["progress"], min(0.99, int(m.group(1)) / 1e6 / self.duration))
            p.wait()
            if self.closed:
                raise RuntimeError("cancelled")
            text = Path(tmp).read_text("utf-8", "replace")
            if p.returncode != 0 and not text.strip():
                errf.seek(0)
                raise RuntimeError("Reading subtitles failed: " + errf.read().decode("utf-8", "replace")[-300:])
            sub["progress"] = 1.0
            return parse_srt_vtt(text)
        finally:
            if p.poll() is None:
                p.kill()
            self.procs.remove(p)
            errf.close()
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def plan(self, audio_idx, sub: dict | None, caps: dict, compat: bool) -> dict:
        v = self.video
        vc = v.get("codec_name", "")
        pix = v.get("pix_fmt", "")
        h = int(v.get("height") or 0)
        dv5 = any(sd.get("dv_profile") == 5 for sd in v.get("side_data_list", []) or [])
        hdr = v.get("color_transfer") in ("smpte2084", "arib-std-b67")
        notes = []
        if vc == "h264":
            v_ok = pix in ("yuv420p", "yuvj420p") and (h <= 1088 or caps["uhd"])
            if not v_ok:
                notes.append("H.264 " + ("10-bit" if "10" in pix else pix) + (" in 4K" if h > 1088 else "") + " is not supported")
        elif vc == "hevc":
            v_ok = caps["hevc"] and pix in ("yuv420p", "yuv420p10le") and not dv5
            if not caps["hevc"]:
                notes.append("this Chromecast cannot play HEVC/x265")
            elif dv5:
                notes.append("Dolby Vision profile 5 gives a purple/green picture")
            elif not v_ok:
                notes.append(f"HEVC pixel format {pix} is not supported")
        elif vc == "vp9":
            v_ok = caps["hevc"] and pix in ("yuv420p", "yuv420p10le")
        else:
            v_ok = False
            notes.append(f"video codec {vc} is not supported")
        burn = bool(sub and sub["kind"] == "bitmap")
        if burn:
            notes.append("image subtitles (PGS/VobSub) must be burned in")
        if compat:
            notes.append("compatibility mode is on")
        live = bool(sub and sub.get("live"))
        h264_hls = live and (self.hls_h264 or (caps.get("hls_no_hevc") and vc != "h264"))
        if h264_hls and not (compat or not v_ok or burn):
            notes.append("your Chromecast cannot play the original picture via HLS (needed for embedded subtitles)")
        need_v = compat or not v_ok or burn or h264_hls

        a = self.audio_by_index(audio_idx)
        a_ok = a is None or (a.get("codec_name") in ("aac", "mp3") and int(a.get("channels") or 2) <= 2)
        if a is not None and not a_ok:
            notes.append(f"audio {a.get('codec_name', '?').upper()} {a.get('channels', '')}ch becomes AAC stereo")

        ext = "" if self.url else Path(self.src).suffix.lower()
        mp4ish = self.format_name.startswith("mov,mp4") and ext in (".mp4", ".m4v", ".mov")
        first_audio = a is None or a is self.audios[0]
        if not self.url and mp4ish and not need_v and a_ok and first_audio:
            mode = "direct"
            human = "Plays directly – no conversion needed, fully seekable."
        elif not need_v:
            mode = "remux"
            human = ("Picture stays original (" + vc.upper() + ")" +
                     ("; only the audio is converted – light for your PC." if not a_ok else "; only repackaged – light for your PC."))
        else:
            mode = "transcode"
            human = (f"Picture is converted to H.264 with {caps['encoder'].replace('h264_', '').upper().replace('LIBX264', 'CPU (x264)')}"
                     " – this asks more of your PC.")
        hls = bool(sub and sub.get("live"))
        if hls:
            if mode == "direct":
                mode = "remux"
            a_ok = a_ok and (a is None or a.get("codec_name") == "aac")
            human += " Embedded subtitles are read along with the stream while it plays (HLS)."
        return {"mode": mode, "human": human, "notes": notes, "burn": burn, "hdr": hdr,
                "hevc": vc == "hevc", "copy_audio": a_ok, "audio": a, "hls": hls}

    def check_input(self):
        """After a long time (pause, next day): check that the download link still works."""
        if not self.url or self.input == self.src or time.time() - self.resolved_at < 1800:
            return
        try:
            req = urllib.request.Request(self.input, headers={"User-Agent": UA, "Range": "bytes=0-0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                r.read(1)
        except Exception:
            log.info("download link expired -> requesting a new one")
            self.input = resolve_stream(self.src, fresh=True)
        self.resolved_at = time.time()

    def keyframe_before(self, t: float) -> float:
        """When copying the picture, ffmpeg starts at a keyframe before t. Measure exactly which
        keyframe that is (same seek as the real stream) so subtitles stay in sync."""
        if t <= 0.5:
            return 0.0
        try:
            args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin"]
            if self.url:
                args += ["-rw_timeout", "20000000"]
            args += ["-ss", f"{t:.3f}", "-copyts", "-i", self.input, "-map", f"0:{self.video['index']}",
                     "-c", "copy", "-frames:v", "1", "-f", "framecrc", "-"]
            out = run(args, 60).stdout.decode("utf-8", "replace")
            tb = re.search(r"#tb 0: (\d+)/(\d+)", out)
            pkt = [ln for ln in out.splitlines() if ln and not ln.startswith("#")]
            if tb and pkt:
                pts = int(pkt[0].split(",")[2])
                k = pts * int(tb.group(1)) / int(tb.group(2)) - self.start_time
                if -1 < k <= t + 0.5:
                    return max(0.0, k)
        except Exception as e:
            log.warning("finding keyframe failed: %s", e)
        return t

    def ffmpeg_cmd(self, plan: dict, start: float, sub: dict | None, hls_dir: Path | None = None) -> list:
        v = self.video
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin"]
        if self.input.lower().startswith(("http://", "https://")):
            cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10"]
        if self.url:
            cmd += ["-rw_timeout", "30000000"]
        if hls_dir:
            cmd += ["-copyts"]   # subtitle files keep source timestamps (video output still starts at 0)
        if start > 0:
            cmd += ["-ss", f"{start:.3f}"]
        cmd += ["-i", self.input]
        a = plan["audio"]
        if plan["mode"] in ("remux", "direct"):
            cmd += ["-map", f"0:{v['index']}", "-c:v", "copy"]
            if plan["hevc"]:
                cmd += ["-tag:v", "hvc1"]
        else:
            caps = ffmpeg_caps()
            w, h = int(v.get("width") or 0), int(v.get("height") or 0)
            src_label = f"[0:{v['index']}]"
            chain = []
            pre = ""
            if plan["burn"] and sub:
                pre = f"{src_label}[0:{sub['index']}]overlay=eof_action=pass[ov];"
                src_label = "[ov]"
            if h > 1080 or w > 1920:
                # Fit inside 1920x1080 (also for wide formats such as 2.39:1 or IMAX 1.90:1):
                # bigger than 1080p needs H.264 level 5, which Cast devices officially don't support.
                # Sides are multiples of 16 (whole macroblocks, no cropping in the stream) and square pixels.
                chain.append("scale=w='if(gt(a,16/9),1920,trunc(1080*a/16)*16)':"
                             "h='if(gt(a,16/9),trunc(1920/a/16)*16,1080)':flags=bicubic,setsar=1")
            if plan["hdr"] and caps["zscale"] and caps["tonemap"]:
                chain.append("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
                             "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv")
            if plan["hdr"]:
                # the picture is SDR now: drop HDR10/HDR10+/Dolby Vision metadata so the H.264 stream
                # (and its MP4 init segment) doesn't claim to be HDR
                chain += [f"sidedata=mode=delete:type={t}" for t in caps.get("hdr_sidedata", [])]
            chain.append("format=yuv420p")
            cmd += ["-filter_complex", pre + src_label + ",".join(chain) + "[v]", "-map", "[v]"]
            cmd += encoder_args(caps["encoder"])
            if hls_dir:
                cmd += ["-force_key_frames", "expr:gte(t,n_forced*2)"]
        if a is not None:
            cmd += ["-map", f"0:{a['index']}"]
            if plan["copy_audio"]:
                cmd += ["-c:a", "copy"]
            else:
                cmd += ["-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000"]
        cmd += ["-map_metadata", "-1", "-map_chapters", "-1", "-sn", "-dn",
                "-max_muxing_queue_size", "4096", "-avoid_negative_ts", "make_zero",
                "-movflags", "frag_keyframe+empty_moov+default_base_moof"]
        if not hls_dir:
            cmd += ["-frag_duration", "2000000"]
        cmd += ["-f", "mp4", "pipe:1"]
        if hls_dir:
            for x in self.subs:
                if x.get("live"):
                    cmd += ["-map", f"0:{x['index']}", "-c:s", "webvtt", "-flush_packets", "1",
                            "-f", "webvtt", str(hls_dir / f"sub{x['index']}.vtt")]
        return cmd


# ================================================================== HLS ==
# Embedded subtitles from an online stream (TorBox, Real-Debrid...) cannot be read up front without
# hammering the server. Instead we read them *along with* the video: the one ffmpeg that already
# downloads the film for the Chromecast also writes every text track to a file. The video is cut into
# small HLS segments and the subtitles are offered as growing HLS subtitle playlists, so the Chromecast
# picks up new subtitle lines while it plays. Zero extra requests to the debrid service.
if IS_WIN:
    CACHE_DIR = Path(os.environ.get("LOCALAPPDATA") or str(Path.home())) / APP / "cache"
else:
    CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")) / "subcast"

HLS_SEG = 4.0        # target video segment length (s); copied video can only be cut at keyframes
HLS_SUBSEG = 6.0     # subtitle segment length (s)
HLS_AHEAD = 90.0     # read at most this far ahead of the Chromecast (s): no more downloading than needed
HLS_KEEP = 240.0     # keep this much already-played video on disk (s)


def _u32(b, o):
    return int.from_bytes(b[o:o + 4], "big")


def _mp4_codec_string(entry: bytes, kind: str, audio_profile: str = "") -> str:
    """RFC 6381 codec string from an MP4 sample entry (for the HLS master playlist)."""
    fourcc = entry[4:8].decode("latin-1")
    if kind == "vide":
        cfg = _box(entry, 8 + 78, len(entry), "avcC") or _box(entry, 8 + 78, len(entry), "hvcC")
        if fourcc in ("avc1", "avc3") and cfg:
            c = entry[cfg[0]:cfg[1]]
            return f"{fourcc}.{c[1]:02X}{c[2]:02X}{c[3]:02X}"
        if fourcc in ("hvc1", "hev1") and cfg:
            c = entry[cfg[0]:cfg[1]]
            space = "" if not c[1] >> 6 else "ABC"[(c[1] >> 6) - 1]
            tier = "H" if c[1] & 0x20 else "L"
            prof = c[1] & 0x1F
            compat = int("{:032b}".format(_u32(c, 2))[::-1], 2)
            cons = list(c[6:12])
            while cons and cons[-1] == 0:
                cons.pop()
            s = f"{fourcc}.{space}{prof}.{compat:X}.{tier}{c[12]}"
            return s + "".join(f".{b:X}" for b in cons)
        return fourcc
    if fourcc == "mp4a":
        return "mp4a.40.5" if "HE" in (audio_profile or "") else "mp4a.40.2"
    return fourcc


def _parse_init(init: bytes, audio_profile: str = "") -> dict:
    """Track info from an fMP4 init segment: {track_id: {ts, kind, codec, dflt}}."""
    tracks = {}
    mv = _box(init, 0, len(init), "moov")
    if not mv:
        raise RuntimeError("no moov in init segment")
    trex = {}
    mvex = _box(init, mv[0], mv[1], "mvex")
    if mvex:
        for typ, ds, de in _boxes(init, *mvex):
            if typ == "trex":
                trex[_u32(init, ds + 4)] = _u32(init, ds + 12)
    for typ, ts_, te in _boxes(init, *mv):
        if typ != "trak":
            continue
        tk = _box(init, ts_, te, "tkhd")
        tid = _u32(init, tk[0] + (20 if init[tk[0]] == 1 else 12))
        md = _box(init, ts_, te, "mdia", "mdhd")
        scale = _u32(init, md[0] + (20 if init[md[0]] == 1 else 12))
        hd = _box(init, ts_, te, "mdia", "hdlr")
        kind = init[hd[0] + 8:hd[0] + 12].decode("latin-1")
        sd = _box(init, ts_, te, "mdia", "minf", "stbl", "stsd")
        entry = init[sd[0] + 8:sd[1]]
        entry = entry[:_u32(entry, 0)]
        tracks[tid] = {"ts": scale, "kind": kind, "codec": _mp4_codec_string(entry, kind, audio_profile),
                       "dflt": trex.get(tid, 0)}
    return tracks


def _parse_moof(moof: bytes, tracks: dict) -> dict:
    """{track_id: (start_seconds, duration_seconds)} for one fragment."""
    out = {}
    mf = _box(moof, 0, len(moof), "moof") or (0, len(moof))
    for typ, ds, de in _boxes(moof, *mf):
        if typ != "traf":
            continue
        tid, dflt, base, dur = None, 0, 0, 0
        for t2, d2, e2 in _boxes(moof, ds, de):
            if t2 == "tfhd":
                fl = int.from_bytes(moof[d2 + 1:d2 + 4], "big")
                tid = _u32(moof, d2 + 4)
                p = d2 + 8 + (8 if fl & 1 else 0) + (4 if fl & 2 else 0)
                dflt = _u32(moof, p) if fl & 8 else tracks.get(tid, {}).get("dflt", 0)
            elif t2 == "tfdt":
                base = int.from_bytes(moof[d2 + 4:d2 + 12], "big") if moof[d2] == 1 else _u32(moof, d2 + 4)
            elif t2 == "trun":
                fl = int.from_bytes(moof[d2 + 1:d2 + 4], "big")
                n = _u32(moof, d2 + 4)
                p = d2 + 8 + (4 if fl & 1 else 0) + (4 if fl & 4 else 0)
                step = 4 * sum(1 for f in (0x100, 0x200, 0x400, 0x800) if fl & f)
                if fl & 0x100:
                    dur += sum(_u32(moof, p + i * step) for i in range(n))
                else:
                    dur += dflt * n
        if tid in tracks:
            sc = tracks[tid]["ts"] or 1
            out[tid] = (base / sc, dur / sc)
    return out


class HlsProducer:
    """Runs the single ffmpeg for one cast session and turns its output into HLS segments plus
    live subtitle tracks. Throttled to stay HLS_AHEAD seconds in front of the Chromecast."""

    def __init__(self, state, session: dict, playhead):
        self.state, self.s, self.m = state, session, session["media"]
        self.playhead = playhead          # function -> current timeline position on the Chromecast (s)
        self.gen = session["gen"]
        self.dir = CACHE_DIR / f"hls-{secrets.token_hex(4)}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.segments: list = []          # dicts: n, start, dur, path
        self.init = None
        self.tracks = {}
        self.vid = None                   # video track id in the fMP4
        self.done = False
        self.error = None
        self.stopped = False
        self.cond = threading.Condition()
        self.hits = 0
        self.seg_hits = 0
        self.fetched = {}                 # what the Chromecast fetched, per kind (for the log)
        self.live_subs = [x for x in self.m.subs if x.get("live")]
        self.vtt_pos = {x["id"]: 0 for x in self.live_subs}
        self.vtt_buf = {x["id"]: "" for x in self.live_subs}
        cmd = self.m.ffmpeg_cmd(session["plan"], session["start"], session["sub"], hls_dir=self.dir)
        log.info("ffmpeg (HLS): %s", " ".join(cmd))
        self.errf = tempfile.TemporaryFile()
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=self.errf, stdin=subprocess.DEVNULL,
                                     bufsize=0, **POPEN_KW)
        self.m.procs.append(self.proc)
        threading.Thread(target=self._run, daemon=True).start()

    # ------------------------------------------------------------ reading --
    def _read(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            c = self.proc.stdout.read(n - len(buf))
            if not c:
                raise EOFError
            buf += c
        return buf

    def _box(self):
        h = self._read(8)
        size, typ = _u32(h, 0), h[4:8].decode("latin-1")
        if size == 1:
            h += self._read(8)
            size = int.from_bytes(h[8:16], "big")
        if size < len(h) or size > (1 << 31):
            raise RuntimeError(f"bad box {typ} size {size}")
        return typ, h + self._read(size - len(h))

    @property
    def produced(self) -> float:
        return self.segments[-1]["start"] + self.segments[-1]["dur"] if self.segments else 0.0

    def _run(self):
        cur, cur_start, cur_end = [], None, None
        pending_moof = None
        head = b""
        try:
            while not self.stopped:
                # throttle: do not read (and therefore not download) far ahead of the Chromecast
                while not self.stopped and self.segments and self.produced > self.playhead() + HLS_AHEAD:
                    self._poll_subs()
                    self._cleanup()
                    time.sleep(0.5)
                typ, box = self._box()
                if self.init is None:
                    head += box
                    if typ == "moov":
                        a = self.s["plan"].get("audio") or {}
                        self.init = head
                        self.tracks = _parse_init(head, a.get("profile", ""))
                        self.vid = next((t for t, v in self.tracks.items() if v["kind"] == "vide"), None)
                        (self.dir / "init.mp4").write_bytes(head)
                    continue
                if typ == "moof":
                    pending_moof = box
                    continue
                if typ != "mdat" or pending_moof is None:
                    continue
                info = _parse_moof(pending_moof, self.tracks)
                frag = pending_moof + box
                pending_moof = None
                v = info.get(self.vid) or next(iter(info.values()), None)
                if v is None:
                    continue
                if cur_start is None:
                    cur_start = v[0]
                cur.append(frag)
                cur_end = v[0] + v[1]
                if cur_end - cur_start >= HLS_SEG:
                    self._flush(cur, cur_start, cur_end)
                    cur, cur_start = [], None
                self._poll_subs()
        except EOFError:
            if cur and not self.stopped:
                self._flush(cur, cur_start, cur_end)
            self.done = not self.stopped
        except Exception as e:
            if not self.stopped:
                self.error = str(e)
                log.warning("HLS: %s", e)
        finally:
            if self.proc.poll() is None and self.stopped:
                self.proc.kill()
            try:
                self.proc.wait(10)
            except Exception:
                pass
            self._poll_subs(final=True)
            self.errf.seek(0)
            err = self.errf.read().decode("utf-8", "replace").strip()
            if err and not self.stopped:
                log.warning("ffmpeg reports: %s", err[-800:])
            if self.done:
                log.info("HLS: end of stream reached (%.0f s)", self.produced)
            with self.cond:
                self.done = True
                self.cond.notify_all()

    def _flush(self, frags, start, end):
        n = len(self.segments)
        p = self.dir / f"seg{n}.m4s"
        try:
            p.write_bytes(b"".join(frags))
        except OSError:
            if self.stopped:
                return          # stopped meanwhile: the folder is already cleaned up
            raise
        with self.cond:
            self.segments.append({"n": n, "start": start, "dur": end - start, "path": p})
            self.cond.notify_all()
        if n == 0:
            log.info("HLS: first segment ready (%.1f s)", end - start)
        if end - start > HLS_SEG * 3 and not getattr(self, "warned_long", False):
            self.warned_long = True
            log.warning("HLS: segment %d is %.1f s long (%.1f MB): the encoder made too few keyframes. "
                        "Some Chromecasts fail on such big segments.", n, end - start, p.stat().st_size / 1e6)

    def _poll_subs(self, final=False):
        """Read new lines from the subtitle files ffmpeg is writing."""
        for sub in self.live_subs:
            p = self.dir / f"sub{sub['index']}.vtt"
            try:
                with open(p, "rb") as f:
                    f.seek(self.vtt_pos[sub["id"]])
                    data = f.read()
            except OSError:
                continue
            if not data:
                continue
            self.vtt_pos[sub["id"]] += len(data)
            buf = (self.vtt_buf[sub["id"]] + data.decode("utf-8", "replace")).replace("\r\n", "\n")
            blocks = buf.split("\n\n")
            self.vtt_buf[sub["id"]] = "" if final else blocks.pop()
            new = parse_srt_vtt("\n\n".join(blocks))
            if new:
                store = self.m.live_cues.setdefault(sub["id"], {})
                for st, en, txt in new:
                    st, en = st - self.m.start_time, en - self.m.start_time   # -copyts: source timestamps
                    store[(round(st, 3), txt)] = (st, en, txt)

    def _cleanup(self):
        limit = self.playhead() - HLS_KEEP
        for seg in self.segments:
            if seg["start"] + seg["dur"] < limit and seg["path"]:
                try:
                    seg["path"].unlink()
                except OSError:
                    pass
                seg["path"] = None

    def stop(self):
        self.stopped = True
        try:
            if self.proc.poll() is None:
                self.proc.kill()
        except Exception:
            pass
        with self.cond:
            self.cond.notify_all()
        shutil.rmtree(self.dir, ignore_errors=True)

    FETCH_NAMES = {"master": "master playlist", "video": "video playlist", "init": "init segment",
                   "seg": "video segments", "subpl": "subtitle playlists", "subseg": "subtitle pieces"}

    def fetch(self, kind: str):
        n = self.fetched.get(kind, 0) + 1
        self.fetched[kind] = n
        if n == 1:
            log.info("HLS: Chromecast fetched the first %s", self.FETCH_NAMES[kind].rstrip("s"))

    def fetch_summary(self) -> str:
        return ", ".join(f"{v} {self.fetched.get(k, 0)}" for k, v in self.FETCH_NAMES.items())

    def wait_ready(self, min_time=HLS_SUBSEG * 2 + 1, timeout=60) -> bool:
        """Wait until enough is read that the video and subtitle playlists both have segments."""
        end = time.time() + timeout
        with self.cond:
            while self.produced < min_time and not self.done and time.time() < end and not self.stopped:
                self.cond.wait(0.5)
        return bool(self.segments)

    # ------------------------------------------------------------ serving --
    def master(self) -> str:
        v = self.tracks.get(self.vid, {})
        codecs = [v.get("codec", "avc1.640028")] + [t["codec"] for t in self.tracks.values() if t["kind"] == "soun"]
        vs = self.m.video
        w, h = int(vs.get("width") or 1920), int(vs.get("height") or 1080)
        if self.s["plan"]["mode"] == "transcode" and (h > 1080 or w > 1920):
            w, h = fit_1080p(w, h)
        lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS"]
        sub = self.s["sub"]
        if sub and sub.get("live"):
            lang = norm_lang(sub.get("lang")) or "en"
            # No DEFAULT/AUTOSELECT: the Chromecast should start with video only. SubCast switches the
            # subtitle track on (EDIT_TRACKS_INFO) once playback runs; loading text during the
            # initial load made some streams fail with MEDIA_UNKNOWN.
            for name, k in self.s["hls_names"].items():
                lines.append(f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="{name}",LANGUAGE="{lang}",'
                             f'DEFAULT=NO,AUTOSELECT=NO,URI="sub{k}.m3u8"')
        bw = int(float(self.m.bitrate or 20e6) * 1.2)
        lines.append(f'#EXT-X-STREAM-INF:BANDWIDTH={bw},CODECS="{",".join(codecs)}",RESOLUTION={w}x{h}'
                     + (',SUBTITLES="subs"' if sub and sub.get("live") else ""))
        lines.append("video.m3u8")
        return "\n".join(lines) + "\n"

    def video_playlist(self) -> str:
        segs = list(self.segments)
        tgt = int(max([HLS_SEG + 2] + [int(x["dur"]) + 1 for x in segs]))
        lines = ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{tgt}", "#EXT-X-MEDIA-SEQUENCE:0",
                 "#EXT-X-PLAYLIST-TYPE:EVENT", "#EXT-X-START:TIME-OFFSET=0,PRECISE=YES",
                 "#EXT-X-INDEPENDENT-SEGMENTS", '#EXT-X-MAP:URI="init.mp4"']
        for x in segs:
            lines += [f"#EXTINF:{x['dur']:.6f},", f"seg{x['n']}.m4s"]
        if self.done:
            lines.append("#EXT-X-ENDLIST")
        return "\n".join(lines) + "\n"

    def sub_covered(self) -> float:
        """Timeline position up to which all subtitle lines have been read."""
        return self.produced if self.done else max(0.0, self.produced - 1.0)

    def sub_playlist(self, k: int) -> str:
        cov = self.sub_covered()
        n = int(cov // HLS_SUBSEG)
        lines = ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{int(HLS_SUBSEG)}",
                 "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:EVENT", "#EXT-X-START:TIME-OFFSET=0,PRECISE=YES"]
        for i in range(n):
            lines += [f"#EXTINF:{HLS_SUBSEG:.3f},", f"k{k}_{i}.vtt"]
        rest = cov - n * HLS_SUBSEG
        if self.done and rest > 0.01:
            lines += [f"#EXTINF:{rest:.3f},", f"k{k}_{n}.vtt"]
        if self.done:
            lines.append("#EXT-X-ENDLIST")
        return "\n".join(lines) + "\n"

    def sub_segment(self, offset: float, i: int) -> str:
        sub = self.s["sub"]
        a, b = i * HLS_SUBSEG, (i + 1) * HLS_SUBSEG
        out = ["WEBVTT", "X-TIMESTAMP-MAP=MPEGTS:0,LOCAL:00:00:00.000", ""]
        store = self.m.live_cues.get(sub["id"], {}) if sub else {}
        shift = offset - self.s["start"]
        ratio = self.s.get("sub_ratio", 1.0)
        for st, en, txt in sorted(store.values()):
            st2, en2 = st * ratio + shift, en * ratio + shift
            if a <= st2 < b or (i == 0 and st2 < 0 < en2):
                out += [f"{fmt_ts(max(0.0, st2))} --> {fmt_ts(en2)}", txt, ""]
        return "\n".join(out)

    def segment(self, n: int):
        """Path of segment n; waits a bit if it is the next one to be produced."""
        end = time.time() + 30
        with self.cond:
            while n >= len(self.segments) and not self.done and not self.stopped and time.time() < end:
                if n > len(self.segments) + 2:
                    break
                self.cond.wait(0.5)
        if n < len(self.segments):
            return self.segments[n]["path"]
        return None


def slot_name(off: float, d: float) -> str:
    return "Subtitles" if d == 0 else f"Subtitles ({off:+.1f} s)"


def _hls_playhead(state, s: dict):
    """Timeline position of the Chromecast for HlsProducer's throttle."""
    def f():
        try:
            if time.time() - s["loaded_at"] < 8:
                return 0.0
            st = state.cast().media_controller.status
            if st.player_state in ("PLAYING", "PAUSED", "BUFFERING"):
                return float(st.adjusted_current_time or 0.0)
        except Exception:
            pass
        return s.get("hls_last_head", 0.0)
    def g():
        v = f()
        s["hls_last_head"] = v
        return v
    return g


# ============================================================ chromecasts ==
def device_caps(model: str | None, cast_type: str | None = None) -> dict:
    m = (model or "").lower()
    modern = any(k in m for k in ("ultra", "google tv", "streamer", "shield", "android tv", "bravia", "philips", "tcl", "hisense"))
    return {"hevc": modern, "uhd": modern}


class FakeCast:
    """Only for tests (SUBCAST_FAKE=1)."""

    class _MC:
        def __init__(self):
            mc = self

            class _St:
                @property
                def adjusted_current_time(self):   # plays along with the wall clock
                    if mc._t0 is None:
                        return 0.0
                    return (time.time() - mc._t0) if self.player_state == "PLAYING" else mc._paused_at
            self.status = _St()
            self._paused_at = 0.0
            self.status.subtitle_tracks = []
            self.status.player_state = "IDLE"
            self.status.duration = None
            self.status.idle_reason = None
            self.status.media_session_id = None
            self.status.current_subtitle_tracks = []
            self.status.content_id = None
            self.last = None
            self._t0 = None

        def send_message(self, msg, callback_function=None, **kw):
            self.last = msg
            log.info("FAKE send %s", json.dumps(msg)[:400])
            if msg.get("type") == "LOAD":
                def answer(msg=msg):
                    # like a real receiver: the old status stays for a moment, then the new media arrives
                    time.sleep(1.5)
                    hls = "mpegurl" in msg["media"].get("contentType", "")
                    if hls and os.environ.get("SUBCAST_FAKE_HLSFAIL") == "1":
                        self.status.player_state, self.status.idle_reason = "IDLE", "ERROR"
                        if callback_function:
                            callback_function(True, {"type": "LOAD_FAILED", "detailedErrorCode": 104})
                        return
                    self.status.content_id = msg["media"]["contentId"]
                    self.status.player_state = "PLAYING" if msg.get("autoplay", True) else "PAUSED"
                    self._paused_at = 0.0
                    self.status.media_session_id = (self.status.media_session_id or 0) + 1
                    self.status.current_subtitle_tracks = list(msg.get("activeTrackIds", []))
                    self._t0 = time.time()
                    self.status.subtitle_tracks = msg["media"].get("tracks", [])
                    if hls:   # like the receiver: tracks from the manifest
                        url = msg["media"]["contentId"]
                        txt = urllib.request.urlopen(url.replace(urllib.parse.urlsplit(url).hostname, "127.0.0.1"), timeout=10).read().decode()
                        tr = []
                        for i, mm in enumerate(re.finditer(r'TYPE=SUBTITLES.*?NAME="([^"]*)".*?URI="([^"]*)"', txt), 1):
                            tr.append({"trackId": i, "type": "TEXT", "name": mm.group(1), "trackContentId": mm.group(2)})
                        self.status.subtitle_tracks = tr
                    if callback_function:
                        callback_function(True, {"type": "MEDIA_STATUS"})
                threading.Thread(target=answer, daemon=True).start()
            elif msg.get("type") == "EDIT_TRACKS_INFO" and msg.get("mediaSessionId") == self.status.media_session_id:
                if "activeTrackIds" in msg:   # a real Chromecast ignores messages without a valid mediaSessionId
                    self.status.current_subtitle_tracks = list(msg["activeTrackIds"])

        def play(self):
            self.status.player_state = "PLAYING"

        def pause(self):
            self._paused_at = self.status.adjusted_current_time
            self.status.player_state = "PAUSED"

        def stop(self):
            self.status.player_state = "IDLE"

        def seek(self, p):
            pass

    def __init__(self, name):
        self.name = name
        self.model_name = "Chromecast Ultra"
        self.media_controller = self._MC()
        self.status = type("S", (), {"volume_level": 0.5})()

    def wait(self, timeout=None):
        pass

    def set_volume(self, v):
        self.status.volume_level = v


class Devices:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.casts: dict = {}
        self.browser = None
        self.zc = None
        self.error = None
        if FAKE:
            return
        if pychromecast is None:
            self.error = "pychromecast is not installed (run the installer again)."
            return
        try:
            self.zc = zeroconf.Zeroconf()
            self.browser = CastBrowser(SimpleCastListener(lambda *a: None, lambda *a: None, lambda *a: None),
                                       self.zc, list(cfg["hosts"]) or None)
            self.browser.start_discovery()
        except Exception as e:
            log.exception("discovery")
            self.error = f"Searching for Chromecasts failed: {e}"

    def list(self) -> list:
        if FAKE:
            return [{"id": "fake1", "name": "Living room (test)", "model": "Chromecast Ultra", "host": "127.0.0.1"},
                    {"id": "fake2", "name": "Bedroom (test)", "model": "Chromecast", "host": "127.0.0.1"}]
        out = []
        if self.browser:
            for uuid, ci in list(self.browser.devices.items()):
                if ci.cast_type and ci.cast_type not in ("cast",):
                    continue  # skip speaker groups and audio-only devices
                out.append({"id": str(uuid), "name": ci.friendly_name or ci.host,
                            "model": ci.model_name or "", "host": ci.host})
        out.sort(key=lambda d: d["name"].lower())
        return out

    def add_host(self, host: str):
        host = host.strip()
        if not host:
            return
        hosts = list(self.cfg["hosts"])
        if host not in hosts:
            hosts.append(host)
            self.cfg["hosts"] = hosts
        if self.browser:
            self.browser.host_browser.add_hosts([host])

    def get(self, dev_id: str):
        if dev_id in self.casts:
            return self.casts[dev_id]
        if FAKE:
            c = FakeCast(next((d["name"] for d in self.list() if d["id"] == dev_id), "Test device"))
        else:
            info = next((ci for u, ci in self.browser.devices.items() if str(u) == dev_id), None) if self.browser else None
            if info is None:
                raise RuntimeError("Chromecast not found (anymore). Click ⟳ to search again.")
            c = pychromecast.get_chromecast_from_cast_info(info, self.zc, tries=3, timeout=10, retry_wait=2)
            c.wait(timeout=15)
            if getattr(c, "status", None) is None:
                raise RuntimeError("No connection with the Chromecast. Is it on, and are you on the same network?")
        self.casts[dev_id] = c
        return c

    def caps(self, dev_id: str) -> dict:
        d = next((d for d in self.list() if d["id"] == dev_id), None)
        return device_caps(d["model"] if d else None)


def local_ip_for(host: str) -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host if host and host != "127.0.0.1" else "8.8.8.8", 8009))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# ===================================================================== app ==
class Stremio:
    """Link with your Stremio account: fetch and write back the watch position.
    We only store the session key (authKey), never your password."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.lib = None
        self.lib_at = 0.0
        self.lock = threading.Lock()
        self.api = os.environ.get("SUBCAST_STREMIO_API", "https://api.strem.io/api/")

    @property
    def linked(self) -> bool:
        return bool(self.cfg["stremio_auth"])

    def call(self, method: str, body: dict):
        req = urllib.request.Request(self.api + method, data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json", "User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            resp = json.loads(r.read().decode("utf-8"))
        if resp.get("error"):
            err = resp["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            if msg == "Session does not exist":
                self.cfg["stremio_auth"] = None
                raise RuntimeError("Stremio session expired: link your account again.")
            if msg == "User not found":
                msg = "Unknown e-mail address"
            elif msg in ("Wrong password", "Wrong passphrase"):
                msg = "Wrong password"
            raise RuntimeError("Stremio: " + str(msg))
        return resp.get("result")

    def login(self, email: str, password: str):
        r = self.call("login", {"type": "Login", "email": email, "password": password, "facebook": False})
        key = (r or {}).get("authKey")
        if not key:
            raise RuntimeError("Stremio returned no session.")
        self.cfg["stremio_user"] = ((r.get("user") or {}).get("email")) or email
        self.cfg["stremio_auth"] = key
        self.lib = None
        log.info("Stremio linked as %s", self.cfg["stremio_user"])

    def logout(self):
        key = self.cfg["stremio_auth"]
        self.cfg["stremio_auth"] = None
        self.lib = None
        if key:
            try:
                self.call("logout", {"type": "Logout", "authKey": key})
            except Exception:
                pass

    def library(self, force=False) -> list:
        with self.lock:
            if self.lib is not None and not force and time.time() - self.lib_at < 60:
                return self.lib
            r = self.call("datastoreGet", {"authKey": self.cfg["stremio_auth"], "collection": "libraryItem",
                                           "ids": [], "all": True})
            items = r if isinstance(r, list) else (r or {}).get("items", [])
            self.lib, self.lib_at = items, time.time()
            return items

    def match(self, file_name: str):
        """Find the matching item in your library (Stremio puts everything you watch there)."""
        g = guess_query(file_name)
        qt = name_tokens(g["query"])
        if not qt:
            return None
        best, best_key = None, None
        for it in self.library():
            typ = it.get("type")
            if typ not in ("movie", "series") or not str(it.get("_id", "")).startswith("tt"):
                continue
            nt = name_tokens(it.get("name", ""))
            if not nt or not (nt <= qt or qt <= nt):
                continue
            if g["season"] and typ != "series":
                continue
            if not g["season"] and typ == "series" and nt != qt:
                continue
            st = it.get("state") or {}
            key = (nt == qt, len(nt & qt), st.get("lastWatched") or "")
            if best_key is None or key > best_key:
                best, best_key = it, key
        if not best:
            return None
        st = best.get("state") or {}
        vid = best["_id"] if best["type"] == "movie" else (
            f"{best['_id']}:{g['season']}:{g['episode']}" if g["season"] else None)
        offset = 0.0
        if vid and (st.get("video_id") == vid or (best["type"] == "movie" and not st.get("video_id"))):
            offset = (st.get("timeOffset") or 0) / 1000.0
        return {"id": best["_id"], "name": best.get("name", ""), "type": best["type"], "video_id": vid,
                "offset": offset, "last": st.get("lastWatched") or ""}

    def push(self, match: dict, pos: float, duration: float):
        """Write the watch position back, so Stremio's 'Continue watching' is right."""
        if not match or not match.get("video_id"):
            return
        r = self.call("datastoreGet", {"authKey": self.cfg["stremio_auth"], "collection": "libraryItem",
                                       "ids": [match["id"]], "all": False})
        items = r if isinstance(r, list) else (r or {}).get("items", [])
        if not items:
            return
        it = items[0]
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{datetime.now(timezone.utc).microsecond // 1000:03d}Z"
        st = it.setdefault("state", {})
        finished = duration and pos > duration * 0.95
        st["timeOffset"] = 0 if finished else int(pos * 1000)
        if duration:
            st["duration"] = int(duration * 1000)
        st["lastWatched"] = now
        st["video_id"] = match["video_id"]
        it["_mtime"] = now
        self.call("datastorePut", {"authKey": self.cfg["stremio_auth"], "collection": "libraryItem", "changes": [it]})
        self.lib = None
        log.info("Stremio updated: %s at %s", match["name"], fmt_ts(pos))


# Subtitle tracks per LOAD: the same subtitles at different delays (relative to the delay at
# load time). The Chromecast fetches them all up front; changing the delay is then simply
# switching to another track - without reloading.
SUB_GRID = [-3.0, -2.5, -2.0, -1.5] + [round(i * 0.1, 1) for i in range(-10, 11)] + [1.5, 2.0, 2.5, 3.0]


class State:
    def __init__(self):
        self.cfg = Config()
        self.cfg.save()   # set the right file permissions right away
        self.devices = Devices(self.cfg)
        self.stremio = Stremio(self.cfg)
        self.lock = threading.RLock()
        self.media: Media | None = None
        self.opening = False
        self.error = None
        self.sid = secrets.token_urlsafe(10)  # secret token for media URLs
        self.session = None   # dict with the playback session
        self.proc = None
        self.proc_lock = threading.Lock()
        self.last_ui = time.time()
        self.last_media = 0.0
        self.port = BASE_PORT
        self.server = None
        self.busy = None      # text of the action in progress
        self.busy_sub = None  # subtitle being read right now (progress)
        self.hls: HlsProducer | None = None

    # ------------------------------------------------------------- helpers --
    def cast(self):
        if not self.session:
            raise RuntimeError("Nothing is being cast.")
        return self.devices.get(self.session["device"])

    def position(self) -> float:
        s = self.session
        if not s:
            return 0.0
        try:
            st = self.cast().media_controller.status
            cur = st.adjusted_current_time or 0.0
        except Exception:
            cur = 0.0
        if s["mode"] == "direct":
            return cur
        return s["start"] + cur

    def _paused(self) -> bool:
        """Is the Chromecast paused on our media? (a reload then stays paused)"""
        try:
            return self.session is not None and self.cast().media_controller.status.player_state == "PAUSED"
        except Exception:
            return False

    def kill_proc(self):
        h, self.hls = self.hls, None
        if h:
            h.stop()
        with self.proc_lock:
            p, self.proc = self.proc, None
        if p and p.poll() is None:
            try:
                p.kill()
                p.wait(5)
            except Exception:
                pass

    def sub_style(self) -> dict:
        return {"fontScale": float(self.cfg["sub_scale"]), "foregroundColor": "#FFFFFFFF",
                "backgroundColor": "#000000AA" if self.cfg["sub_bg"] else "#00000000",
                "edgeType": "NONE" if self.cfg["sub_bg"] else "OUTLINE", "edgeColor": "#000000FF",
                "fontFamily": "Arial", "fontGenericFamily": "SANS_SERIF", "windowType": "NONE"}

    def _dev_caps(self, dev_id) -> dict:
        return {**self.devices.caps(dev_id), "hls_no_hevc": dev_id in (self.cfg["hls_h264_devices"] or [])}

    def _hook_errors(self, mc):
        """Log the Chromecast's own error messages (pychromecast does not pass most of them on)."""
        if getattr(mc, "_subcast_hooked", False) or not hasattr(mc, "receive_message"):
            return
        orig = mc.receive_message

        def receive(message, data, orig=orig):
            try:
                typ = data.get("type")
                if typ in ("ERROR", "LOAD_FAILED", "LOAD_CANCELLED", "INVALID_REQUEST"):
                    code = data.get("detailedErrorCode")
                    self.cast_error = (time.time(), data)
                    log.warning("Chromecast error message: %s%s | %s", typ,
                                f" {code} {CAST_ERRORS.get(code, '')}".rstrip() if code else "",
                                json.dumps({k: v for k, v in data.items() if k not in ("requestId",)})[:400])
                elif typ == "MEDIA_STATUS":
                    for it in data.get("status") or []:
                        if it.get("idleReason") == "ERROR":
                            self.cast_error = (time.time(), it)
                            log.warning("Chromecast status: IDLE because of an ERROR | %s",
                                        json.dumps({k: v for k, v in it.items() if k != "media"})[:400])
            except Exception:
                pass
            return orig(message, data)
        mc.receive_message = receive
        mc._subcast_hooked = True

    def send(self, msg: dict, callback=None):
        mc = self.cast().media_controller
        self._hook_errors(mc)
        if msg.get("type") != "LOAD":
            # Every command except LOAD must say which media session it is about,
            # otherwise the Chromecast silently ignores it.
            msid = getattr(mc.status, "media_session_id", None)
            if msid is None:
                raise RuntimeError("The Chromecast is not playing anything (yet).")
            msg = {**msg, "mediaSessionId": msid}
        log.info("-> Chromecast: %s", json.dumps({k: v for k, v in msg.items() if k != "media"})[:300])
        if callback:
            mc.send_message(msg, inc_session_id=True, callback_function=callback)
        else:
            mc.send_message(msg, inc_session_id=True)

    # ------------------------------------------------------------- actions --
    def open(self, src: str):
        src = src.strip().strip('"')
        if not src:
            raise RuntimeError("No file or link given.")
        if is_url(src):
            if urllib.parse.urlsplit(src).scheme.lower() not in ("http", "https"):
                raise RuntimeError("Only http:// and https:// links are supported.")
        elif not Path(src).is_file():   # also stops ffmpeg pseudo-protocols such as "concat:"
            raise RuntimeError("File not found.")
        if not FFPROBE or not FFMPEG:
            raise RuntimeError("ffmpeg/ffprobe not found. Run the installer again.")
        with self.lock:
            self.opening = True
        try:
            m = Media(src)
            if self.stremio.linked:
                try:
                    m.stremio = self.stremio.match(m.file_name or m.title)
                    log.info("Stremio-match: %s", m.stremio)
                except Exception as e:
                    log.warning("Stremio: %s", e)
        finally:
            with self.lock:
                self.opening = False
        with self.lock:
            if self.media is not None and self.media is not m:
                if not (self.session and self.session.get("media") is self.media):
                    self.media.close()  # leave what is playing now alone
            self.media = m
            rec = [r for r in self.cfg["recent"] if r.get("src") != m.src]
            rec.insert(0, {"src": m.src, "title": m.title})
            self.cfg["recent"] = rec[:RECENT_MAX]
        log.info("opened: %s (%s, %s)", m.src, m.video.get("codec_name"), [a.get("codec_name") for a in m.audios])
        return m

    def resume_for(self, m: Media) -> dict:
        """Where did you stop? The most recent of SubCast and Stremio wins."""
        loc = self.cfg["resume"].get(m.key) or self.cfg["resume"].get(m.src)
        if isinstance(loc, (int, float)):
            loc = {"pos": loc, "ts": ""}
        best = {"pos": 0, "source": None}
        if loc and loc.get("pos"):
            best = {"pos": loc["pos"], "source": "SubCast", "ts": loc.get("ts", "")}
        st = m.stremio
        if st and st.get("offset", 0) > 30 and (not best["source"] or st.get("last", "") >= best.get("ts", "")):
            best = {"pos": st["offset"], "source": "Stremio", "ts": st.get("last", "")}
        return best

    def media_info(self, dev_id=None, audio=None, sub="auto") -> dict | None:
        m = self.media
        if not m:
            return None
        caps = ffmpeg_caps()
        dc = self._dev_caps(dev_id) if dev_id else {"hevc": False, "uhd": False}
        audio = audio if audio is not None else m.default_audio()
        sub_id = m.default_sub(self.cfg["sub_langs"]) if sub == "auto" else sub
        plan = m.plan(audio, m.sub_by_id(sub_id), {**dc, **caps}, bool(self.cfg["compat"]))
        v = m.video
        fast = m.fast_reader() is not None
        return {
            "src": m.src, "title": m.title, "url": m.url, "duration": m.duration,
            "video": f"{v.get('codec_name', '?').upper()} {v.get('width')}×{v.get('height')}"
                     + (" HDR" if plan["hdr"] else ""),
            "audios": [{"index": a["index"], "label": " · ".join(x for x in [
                lang_label((a.get("tags") or {}).get("language")) or f"Track {i + 1}",
                (a.get("tags") or {}).get("title", ""),
                f"{a.get('codec_name', '').upper()} {a.get('channels', '')}ch"] if x)}
                for i, a in enumerate(m.audios)],
            "audio": audio,
            "subs": [{"id": s["id"], "label": s["label"],
                      "live": bool(s.get("live")),
                      "slow": bool(m.url and not s.get("live") and not fast and s["kind"] == "embedded" and s["id"] not in m.cue_cache)}
                     for s in m.subs],
            "search": guess_query(m.file_name or m.title),
            "sub": sub_id, "plan": {k: plan[k] for k in ("mode", "human", "notes")},
            "resume": self.resume_for(m),
            "stremio": ({"name": m.stremio["name"], "video_id": m.stremio["video_id"]} if m.stremio else None),
        }

    def _ensure_cues(self, m: Media, sub) -> bool:
        """True when the subtitles are ready; otherwise they are read in the background."""
        if sub and sub.get("live"):
            if m.hls_failed:
                raise RuntimeError("Your Chromecast cannot play the stream with embedded subtitles. "
                                   "Use 🌐 Search subtitles online.")
            return True     # read along with the stream while it plays
        if not sub or sub["kind"] == "bitmap" or sub["id"] in m.cue_cache:
            return True
        remote = bool(m.url and sub["kind"] == "embedded")
        if remote and not m.fast_reader():
            return False            # slow path (read the whole stream): casting starts at once, subtitles follow
        self.busy_sub = sub         # local or MKV/MP4 index: a few seconds, with progress
        try:
            m.cues(sub, slow_ok=not remote)
        except LookupError:
            return False            # fast path failed: then in the background after all
        finally:
            self.busy_sub = None
        return True

    def switch_device(self, dev_id: str) -> bool:
        """Move what is playing to another Chromecast, at the same spot and with the same settings."""
        s = self.session
        if not dev_id:
            raise RuntimeError("Choose a Chromecast first.")
        if not s or s["device"] == dev_id:
            self.cfg["device"] = dev_id
            return False
        pos = self.position()
        sub = s.get("pending_sub") or s["sub"]
        keep = {"sub_offset": s["sub_offset"], "sub_on": s["sub_on"], "sub_ratio": s.get("sub_ratio", 1.0),
                "sync_points": s.get("sync_points", [])}
        self._sync_out(s)
        try:
            self.cast().media_controller.stop()
        except Exception as e:
            log.warning("stopping the previous Chromecast: %s", e)
        self.kill_proc()
        log.info("moving playback to another Chromecast at %s", fmt_ts(pos))
        self.play(dev_id, s["audio"], sub["id"] if sub else None, pos, keep=keep)
        return True

    def play(self, dev_id: str, audio, sub_id, start: float = 0.0, keep: dict | None = None):
        m = self.media
        if not m:
            raise RuntimeError("Choose a video first.")
        if not dev_id:
            raise RuntimeError("Choose a Chromecast first.")
        self.cfg["device"] = dev_id
        sub = m.sub_by_id(sub_id) if sub_id else None
        pending = None if self._ensure_cues(m, sub) else sub
        dc = self._dev_caps(dev_id)
        plan = m.plan(audio, sub, {**dc, **ffmpeg_caps()}, bool(self.cfg["compat"]))
        dev = next((d for d in self.devices.list() if d["id"] == dev_id), {})
        log.info("device: %s (model '%s', HEVC %s) | video: %s %s | choice: %s | reasons: %s",
                 dev.get("name"), dev.get("model"), "yes" if dc["hevc"] else "no", m.video.get("codec_name"),
                 m.video.get("pix_fmt"), plan["mode"], "; ".join(plan["notes"]) or "-")
        self.busy = "Connecting to the Chromecast…"
        try:
            cast = self.devices.get(dev_id)
        finally:
            self.busy = None
        host = getattr(getattr(cast, "cast_info", None), "host", None) or "127.0.0.1"
        ip = local_ip_for(host)
        with self.lock:
            old = self.session
            if old is not None:
                self._sync_out(old)
                if old["media"] is not m:
                    old["media"].close()
            self.session = {"media": m, "device": dev_id, "audio": audio, "sub": None if pending else sub,
                            "plan": plan, "pending_sub": pending, "pending_error": None,
                            "mode": plan["mode"], "start": 0.0, "sub_offset": 0.0, "sub_on": sub is not None,
                            "ip": ip, "gen": 0, "loaded_at": 0.0, "hits_at_load": 0, "hits": 0,
                            "slots": {}, "fetched": set(), "active": None, "src": m.src, "dev_caps": dc,
                            **(keep or {})}
        self._load(start)
        if pending:
            threading.Thread(target=self._finish_pending, args=(self.session, m, pending), daemon=True).start()

    def _finish_pending(self, s, m, sub):
        try:
            m.cues(sub)
        except Exception as e:
            log.warning("reading subtitles: %s", e)
            s["pending_sub"] = None
            if not m.closed:
                s["pending_error"] = str(e)
            return
        if self.session is s and s.get("pending_sub") is sub:
            s["sub"], s["pending_sub"], s["sub_on"] = sub, None, True
            log.info("subtitles ready -> showing them now")
            try:
                self._apply_subs()
            except Exception as e:
                s["pending_error"] = str(e)

    def _load(self, pos: float):
        """(Re)load the media on the Chromecast from position pos (seconds)."""
        s = self.session
        m = s["media"]
        pos = max(0.0, min(pos, max(0.0, m.duration - 2))) if m.duration else max(0.0, pos)
        m.check_input()
        s["gen"] += 1
        base = f"http://{s['ip']}:{self.port}/m/{self.sid}"
        if s["plan"].get("hls"):
            return self._load_hls(pos, base)
        if s["mode"] == "direct":
            s["start"] = 0.0
            url = f"{base}/direct{Path(m.src).suffix.lower()}?g={s['gen']}"
            current = pos
        else:
            self.kill_proc()
            if s["plan"]["mode"] == "remux":
                self.busy = "Finding the start point…"
                try:
                    s["start"] = m.keyframe_before(pos)
                finally:
                    self.busy = None
            else:
                s["start"] = pos
            url = f"{base}/stream.mp4?g={s['gen']}"
            current = 0.0
        s["slots"], s["fetched"], s["active"] = {}, set(), None
        tracks, active = [], []
        sub = s["sub"]
        if sub and sub["kind"] != "bitmap":
            base_off = s["sub_offset"]
            lang = norm_lang(sub.get("lang")) or "und"
            for k, d in enumerate(SUB_GRID, start=1):
                off = round(base_off + d, 2)
                s["slots"][k] = (sub, off)
                tracks.append({"trackId": k, "type": "TEXT", "subtype": "SUBTITLES",
                               "trackContentId": f"{base}/t/{s['gen']}/{k}.vtt", "trackContentType": "text/vtt",
                               "language": lang,
                               "name": slot_name(off, d)})
                if d == 0:
                    s["active"] = k
            if s["sub_on"]:
                active = [s["active"]]
        media = {"contentId": url, "contentType": "video/mp4", "streamType": "BUFFERED",
                 "metadata": {"metadataType": 0, "title": m.title, "subtitle": APP},
                 "tracks": tracks, "textTrackStyle": self.sub_style()}
        msg = {"type": "LOAD", "media": media, "autoplay": not self._paused(), "currentTime": current,
               "activeTrackIds": active, "customData": {}}
        s["loaded_at"] = time.time()
        s["hits_at_load"] = s["hits"]
        log.info("LOAD %s from %.1fs (mode %s)", url, pos, s["mode"])
        self.send(msg)

    def _load_hls(self, pos: float, base: str, autoplay: bool = True):
        """Cast as HLS: one ffmpeg reads the stream; embedded subtitles are read along with it."""
        s = self.session
        m = s["media"]
        paused = self._paused()
        self.kill_proc()
        if s["plan"]["mode"] == "remux":
            self.busy = "Finding the start point…"
            try:
                s["start"] = m.keyframe_before(pos)
            finally:
                self.busy = None
        else:
            s["start"] = pos
        s["slots"], s["fetched"], s["active"] = {}, set(), None
        sub = s["sub"]
        s["hls_slots"], s["hls_names"], s["hls_first"] = {}, {}, None
        if sub and sub.get("live"):
            for k, d in enumerate(SUB_GRID, start=1):
                off = round(s["sub_offset"] + d, 2)
                s["hls_slots"][k] = (sub, off)
                s["hls_names"][slot_name(off, d)] = k
                if d == 0:
                    s["hls_first"] = k
        s["loaded_at"] = time.time()
        s["hls_last_head"] = 0.0
        prod = self.hls = HlsProducer(self, s, _hls_playhead(self, s))
        self.busy = "Starting the stream…"
        try:
            ok = prod.wait_ready(timeout=90)
        finally:
            self.busy = None
        if not ok:
            raise RuntimeError("The stream did not start: " + (prod.error or "no data received"))
        url = f"{base}/h/{s['gen']}/master.m3u8?n={secrets.token_hex(3)}"   # unique: never mistaken for the previous one
        media = {"contentId": url, "contentType": "application/x-mpegurl", "streamType": "BUFFERED",
                 "hlsSegmentFormat": "fmp4", "hlsVideoSegmentFormat": "fmp4",
                 "metadata": {"metadataType": 0, "title": m.title, "subtitle": APP},
                 "textTrackStyle": self.sub_style()}
        s["loaded_at"] = time.time()
        s["hits_at_load"] = s["hits"]
        s["hls_url"], s["hls_resp"] = url, None
        try:
            s["hls_old_msid"] = self.cast().media_controller.status.media_session_id
        except Exception:
            s["hls_old_msid"] = None

        def on_answer(ok, data, s=s):      # the Chromecast's answer to this LOAD (MEDIA_STATUS or LOAD_FAILED)
            s["hls_resp"] = data if (ok and data) else {"type": "NO_ANSWER"}
        mm = re.search(r'CODECS="([^"]*)",RESOLUTION=(\S+?)(?:,|$)', prod.master(), re.M)
        if mm:
            init = prod.init or b""
            tags = [t for t in ("avcC", "hvcC", "colr", "pasp", "btrt", "mdcv", "clli", "dvcC", "dvvC", "dvwC",
                                "mp4a", "ac-3", "ec-3") if t.encode() in init]
            log.info("HLS: codecs %s, %s (init segment boxes: %s)", mm.group(1), mm.group(2), " ".join(tags))
        log.info("LOAD %s from %.1fs (mode %s + HLS, embedded subtitles read along)", url, pos, s["mode"])
        self.send({"type": "LOAD", "media": media, "autoplay": autoplay and not paused, "currentTime": 0,
                   "customData": {}}, callback=on_answer)
        gen = s["gen"]
        threading.Thread(target=self._map_hls_tracks, args=(s, gen), daemon=True).start()
        threading.Thread(target=self._watch_hls, args=(s, gen, prod), daemon=True).start()

    def _hls_status(self, s):
        """The Chromecast's media status, but only once it is about our HLS stream (not the previous media)."""
        try:
            st = self.cast().media_controller.status
        except Exception:
            return None
        if getattr(st, "content_id", None) != s.get("hls_url"):
            return None
        old = s.get("hls_old_msid")
        if old is not None and getattr(st, "media_session_id", None) == old:
            return None       # still the status of the previous media
        return st

    def _map_hls_tracks(self, s, gen):
        """The Chromecast numbers HLS subtitle tracks itself: find out which number is which offset."""
        if not s["hls_slots"]:
            return
        end = time.time() + 45
        while time.time() < end and self.session is s and s["gen"] == gen:
            st = self._hls_status(s)
            tracks = list(getattr(st, "subtitle_tracks", None) or []) if st else []
            slots = {}
            for t in tracks:
                if t.get("type") != "TEXT":
                    continue
                k = s["hls_names"].get(t.get("name"))
                if k is None:
                    mm = re.search(r"sub(\d+)\.m3u8", str(t.get("trackContentId", "")))
                    k = int(mm.group(1)) if mm else None
                if k in s["hls_slots"]:
                    slots[t["trackId"]] = s["hls_slots"][k]
            if slots and getattr(st, "player_state", "") not in ("PLAYING", "PAUSED") and time.time() < end - 25:
                time.sleep(0.5)     # switch subtitles on only once the video really plays
                continue
            if slots:
                s["slots"] = slots
                s["hls_subs_on_at"] = time.time()
                log.info("Chromecast reports %d subtitle tracks in the HLS stream (player: %s)",
                         len(slots), getattr(st, "player_state", "?"))
                try:
                    self._apply_subs()
                except Exception as e:
                    log.warning("subtitles: %s", e)
                return
            time.sleep(1)
        if self.session is s and s["gen"] == gen:
            log.warning("Chromecast did not report the subtitle tracks of the HLS stream")

    def _watch_hls(self, s, gen, prod):
        """If the Chromecast cannot play our HLS stream: fall back to the normal stream without these subtitles."""
        end = time.time() + 45
        reason = None
        while time.time() < end:
            time.sleep(1)
            if self.session is not s or s["gen"] != gen:
                return
            r = s.get("hls_resp") or {}
            if r.get("type") in ("LOAD_FAILED", "LOAD_CANCELLED", "INVALID_REQUEST", "ERROR"):
                code = r.get("detailedErrorCode")
                reason = "the Chromecast answered %s%s%s" % (
                    r.get("type"), f" ({r['reason']})" if r.get("reason") else "",
                    f", error {code} {CAST_ERRORS.get(code, '')}".rstrip() if code else "")
                break
            if prod.error:
                reason = "reading the stream failed: " + prod.error
                break
            st = self._hls_status(s)
            if st is None:
                continue
            if st.player_state == "IDLE" and getattr(st, "idle_reason", None) == "ERROR":
                reason = "the Chromecast reports a playback error"
                break
            if prod.seg_hits and st.player_state in ("PLAYING", "PAUSED", "BUFFERING"):
                log.info("Chromecast plays the HLS stream (fetched: %s)", prod.fetch_summary())
                return
        else:
            if prod.seg_hits:
                log.info("HLS: the Chromecast fetches video segments (fetched: %s)", prod.fetch_summary())
                return
            reason = "no video segments fetched within 45 s" + (
                "" if s.get("hls_resp") else " and no answer to the LOAD")
        ce = getattr(self, "cast_error", None)
        if ce and ce[0] >= s["loaded_at"]:
            code = ce[1].get("detailedErrorCode")
            if code:
                reason += f" (error {code} {CAST_ERRORS.get(code, '')})".replace(" )", ")")
        if s.get("hls_subs_on_at"):
            reason += " %.1f s after SubCast switched the subtitles on" % (time.time() - s["hls_subs_on_at"])
        log.warning("Chromecast cannot play the HLS stream: %s (fetched: %s)", reason, prod.fetch_summary())
        m = s["media"]
        if s["plan"]["mode"] != "transcode" and not m.hls_h264 and ffmpeg_caps().get("encoder"):
            # second try: the same HLS stream, but with the picture converted to H.264 (always playable)
            m.hls_h264 = True
            if s["plan"].get("hevc") and s["device"] not in (self.cfg["hls_h264_devices"] or []):
                self.cfg["hls_h264_devices"] = (self.cfg["hls_h264_devices"] or []) + [s["device"]]
                log.info("remembered: this Chromecast cannot play HEVC via HLS -> next time H.264 right away")
            s["plan"] = m.plan(s["audio"], s["sub"], {**s["dev_caps"], **ffmpeg_caps()}, bool(self.cfg["compat"]))
            s["mode"] = s["plan"]["mode"]
            log.warning("-> trying again with the picture converted to H.264 (1080p) for HLS")
            s["pending_error"] = ("Your Chromecast could not play the original picture with embedded subtitles. "
                                  "Trying again with the picture converted to H.264 (1080p)…")
            try:
                self._load(max(0.0, s["start"] + s.get("hls_last_head", 0.0)))
            except Exception as e:
                log.warning("H.264 retry: %s", e)
            return
        log.warning("-> normal stream without embedded subtitles")
        m.hls_failed = True
        s["sub"], s["sub_on"] = None, False
        s["plan"] = m.plan(s["audio"], None, {**s["dev_caps"], **ffmpeg_caps()}, bool(self.cfg["compat"]))
        s["mode"] = s["plan"]["mode"]
        s["pending_error"] = ("Your Chromecast could not play the stream with embedded subtitles, so it now plays "
                              "without them. Use 🌐 Search subtitles online.")
        try:
            self._load(max(0.0, s["start"] + s.get("hls_last_head", 0.0)))
        except Exception as e:
            log.warning("fallback: %s", e)

    def _apply_subs(self):
        """Subtitles on/off, another track or delay: in real time when possible, otherwise reload."""
        s = self.session
        sub = s["sub"]
        if s["plan"].get("hls") and not s["slots"] and s.get("hls_slots"):
            return          # tracks not known yet; _map_hls_tracks applies the settings when they are
        if not sub or sub["kind"] == "bitmap" or not s["sub_on"]:
            if s["slots"]:
                self._set_tracks([])
            elif sub and sub["kind"] != "bitmap":
                self._load(self.position())   # no tracks loaded yet (e.g. subtitles came later)
            return
        target = round(s["sub_offset"], 2)
        k = next((k for k, (ss, off) in s["slots"].items() if ss is sub and abs(off - target) < 0.001), None)
        if k is None:
            log.info("subtitles/delay not in the loaded tracks -> reloading at the same spot")
            self._load(self.position())
            return
        s["active"] = k
        self._set_tracks([k])

    def _set_tracks(self, ids: list):
        s = self.session
        self.send({"type": "EDIT_TRACKS_INFO", "activeTrackIds": ids})
        gen = s["gen"]
        s["edit_seq"] = seq = s.get("edit_seq", 0) + 1

        def verify():   # check that the Chromecast really did it; if not, reload
            time.sleep(3)
            if self.session is not s or s["gen"] != gen or s["edit_seq"] != seq:
                return   # reloaded meanwhile or a newer change: that one checks itself
            try:
                st = self.cast().media_controller.status
                now = list(getattr(st, "current_subtitle_tracks", None) or [])
                if sorted(now) == sorted(ids):
                    log.info("Chromecast confirms subtitle tracks %s", now)
                elif st.player_state not in ("PLAYING", "PAUSED"):
                    log.info("subtitle tracks not checked (Chromecast is %s)", st.player_state)
                else:
                    if s["plan"].get("hls"):
                        log.warning("Chromecast shows tracks %s instead of %s (HLS)", now, ids)
                        return
                    log.warning("Chromecast shows tracks %s instead of %s -> reloading", now, ids)
                    self._load(self.position())
            except Exception as e:
                log.warning("checking subtitles: %s", e)
        threading.Thread(target=verify, daemon=True).start()

    def live_change(self, audio, sub_id):
        """Switch audio/subtitles while watching, without 'Apply'."""
        s = self.session
        if not s:
            raise RuntimeError("Nothing is being cast.")
        m = s["media"]
        sub = m.sub_by_id(sub_id) if sub_id else None
        new_plan = m.plan(audio, sub, {**s["dev_caps"], **ffmpeg_caps()}, bool(self.cfg["compat"]))
        needs_reload = (audio != s["audio"] or new_plan["mode"] != s["plan"]["mode"]
                        or new_plan["burn"] != s["plan"]["burn"] or new_plan["hls"] != s["plan"].get("hls")
                        or (new_plan["hls"] and sub is not s["sub"]))
        ready = self._ensure_cues(m, sub)
        s["audio"], s["plan"], s["mode"] = audio, new_plan, new_plan["mode"]
        if not ready:
            s["pending_sub"], s["pending_error"] = sub, None
            threading.Thread(target=self._finish_pending, args=(s, m, sub), daemon=True).start()
        else:
            s["pending_sub"] = None
            s["sub"], s["sub_on"] = sub, sub is not None
        if needs_reload:
            self._load(self.position())
        elif ready:
            self._apply_subs()   # (otherwise _finish_pending does it as soon as the subtitles are ready)

    def control(self, action: str, value=None):
        s = self.session
        if not s:
            raise RuntimeError("Nothing is being cast.")
        mc = self.cast().media_controller
        if action == "play":
            st = mc.status
            if st.player_state == "IDLE":   # connection lost after a long pause: restart
                self._load(s.get("last_pos", 0))
            else:
                mc.play()
        elif action == "pause":
            s["last_pos"] = self.position()
            mc.pause()
            self._sync_out(s)
        elif action == "stop":
            self._sync_out(s)
            try:
                mc.stop()
            except Exception:
                pass
            self.kill_proc()
            self.session = None
        elif action in ("seek", "skip"):
            pos = float(value) if action == "seek" else self.position() + float(value)
            pos = max(0.0, pos)
            if s["mode"] == "direct":
                mc.seek(pos)
            else:
                self._load(pos)
        elif action == "volume":
            self.cast().set_volume(max(0.0, min(1.0, float(value))))
        elif action == "sub_delay":
            s["sub_offset"] = round(s["sub_offset"] + float(value), 2)
            self._apply_subs()
        elif action == "sub_delay_reset":
            s["sub_offset"] = 0.0
            s["sync_points"] = []
            if s.get("sub_ratio", 1.0) != 1.0:
                s["sub_ratio"] = 1.0
                self._load(self.position())
            else:
                self._apply_subs()
        elif action == "sub_sync":
            self.sync_to_line(float(value))
        elif action == "sub_toggle":
            s["sub_on"] = not s["sub_on"]
            self._apply_subs()
        elif action == "sub_style":
            if value and "scale" in value:
                self.cfg["sub_scale"] = max(0.5, min(2.5, float(value["scale"])))
            if value and "bg" in value:
                self.cfg["sub_bg"] = bool(value["bg"])
            self.send({"type": "EDIT_TRACKS_INFO", "textTrackStyle": self.sub_style()})
        else:
            raise RuntimeError(f"Unknown action {action}")

    def sub_lines(self, q: str = "") -> dict:
        """Subtitle lines for 'sync to a line': around the current position, or matching a search."""
        s = self.session
        if not s or not s["sub"] or s["sub"]["kind"] == "bitmap":
            raise RuntimeError("No subtitles are being shown.")
        cues = s["media"].cues(s["sub"])
        pos = self.position()
        ratio, off = s.get("sub_ratio", 1.0), s["sub_offset"]

        def norm(t):
            import unicodedata
            t = unicodedata.normalize("NFKD", re.sub(r"<[^>]+>", "", t)).encode("ascii", "ignore").decode()
            return re.sub(r"[^a-z0-9 ]+", "", t.lower().replace("\n", " "))
        items = [{"t": c[0], "shown": c[0] * ratio + off, "text": re.sub(r"<[^>]+>", "", c[2])} for c in cues]
        if q.strip():
            nq = norm(q).strip()
            items = [x for x in items if nq in norm(x["text"])]
            items.sort(key=lambda x: abs(x["shown"] - pos))
            items = sorted(items[:60], key=lambda x: x["t"])
        else:
            items = [x for x in items if pos - 120 <= x["shown"] <= pos + 45]
        return {"pos": pos, "items": items[:80], "total": len(cues)}

    def sync_to_line(self, t: float):
        """The line that starts at t (in the subtitle file) is spoken right now: move all subtitles.
        Two lines far apart also correct a speed difference (e.g. 25 vs 23.976 fps release)."""
        s = self.session
        pos = self.position()
        pts = [p for p in s.get("sync_points", []) if abs(p[0] - t) > 300]
        old_ratio = s.get("sub_ratio", 1.0)
        ratio = old_ratio
        if pts:
            t0, p0 = pts[-1]
            r = (pos - p0) / (t - t0)
            if 0.9 < r < 1.1:
                ratio = round(r, 5) if abs(r - 1) > 0.0008 else 1.0
        s["sync_points"] = pts[-1:] + [(t, pos)]
        s["sub_ratio"] = ratio
        s["sub_offset"] = round(pos - t * ratio, 2)
        log.info("synced to a line: line at %.1fs is spoken at %.1fs -> delay %+.2fs, speed x%.5f",
                 t, pos, s["sub_offset"], ratio)
        if ratio != old_ratio:
            self._load(pos)
        else:
            self._apply_subs()

    def _sync_out(self, s=None):
        """Save the position (locally) and - if linked - write it back to Stremio."""
        s = s or self.session
        if not s:
            return
        m = s["media"]
        pos = self.position() if s is self.session else s.get("last_pos", 0)
        res = {k: v for k, v in self.cfg["resume"].items() if k not in (m.key, m.src)}
        if 60 < pos < (m.duration or 1e9) - 300:
            res[m.key] = {"pos": round(pos), "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")}
        self.cfg["resume"] = dict(list(res.items())[-50:])
        if self.stremio.linked and self.cfg["stremio_push"] and m.stremio and pos > 30:
            def push():
                try:
                    self.stremio.push(m.stremio, pos, m.duration)
                except Exception as e:
                    log.warning("updating Stremio: %s", e)
            threading.Thread(target=push, daemon=True).start()

    def status(self) -> dict:
        s = self.session
        out = {"playing": None}
        if s:
            try:
                cast = self.cast()
                st = cast.media_controller.status
                state = st.player_state
                out["playing"] = {
                    "state": state, "position": self.position(),
                    "duration": s["media"].duration,
                    "volume": getattr(cast.status, "volume_level", None) if getattr(cast, "status", None) else None,
                    "sub_on": s["sub_on"], "sub_offset": s["sub_offset"], "mode": s["mode"],
                    "sub_ratio": s.get("sub_ratio", 1.0),
                    "has_sub": bool(s["sub"] and s["sub"]["kind"] != "bitmap"),
                    "sub": s["sub"]["id"] if s["sub"] else (s["pending_sub"]["id"] if s.get("pending_sub") else ""),
                    "audio": s["audio"],
                    "pending_sub": ({"label": s["pending_sub"]["label"], "progress": s["pending_sub"].get("progress", 0)}
                                    if s.get("pending_sub") else None),
                    "pending_error": s.get("pending_error"),
                    "title": s["media"].title, "src": s["media"].src,
                    "stremio": bool(s["media"].stremio and self.stremio.linked and self.cfg["stremio_push"]),
                    "idle_reason": getattr(st, "idle_reason", None),
                    "no_contact": (time.time() - s["loaded_at"] > 12 and s["hits"] == s["hits_at_load"]
                                   and state in ("IDLE", "UNKNOWN", "BUFFERING")),
                }
                if state in ("PLAYING", "BUFFERING", "PAUSED"):
                    s["last_pos"] = out["playing"]["position"]
                    if time.time() - s.get("saved_at", time.time() - 25) > 60:   # save/sync every minute
                        s["saved_at"] = time.time()
                        self._sync_out(s)
                    s.setdefault("saved_at", time.time())
            except Exception as e:
                out["playing"] = {"state": "ERROR", "error": str(e)}
        return out


ST: State | None = None


# ====================================================================== QR ==
# Small QR code encoder (byte mode, error correction level M, versions 1-10) for the phone link.
# No extra package needed; it only turns the link into black and white squares.
_QR_M = {1: (10, [(1, 16)]), 2: (16, [(1, 28)]), 3: (26, [(1, 44)]), 4: (18, [(2, 32)]),
         5: (24, [(2, 43)]), 6: (16, [(4, 27)]), 7: (18, [(4, 31)]), 8: (22, [(2, 38), (2, 39)]),
         9: (22, [(3, 36), (2, 37)]), 10: (26, [(4, 43), (1, 44)])}
_QR_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38],
             8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50]}


def _gf_tables():
    exp, log_ = [0] * 512, [0] * 256
    x = 1
    for i in range(255):
        exp[i], log_[x] = x, i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    return exp, log_


_GF_EXP, _GF_LOG = _gf_tables()


def _rs_ec(data: list, n: int) -> list:
    gen = [1]
    for i in range(n):          # generator polynomial: product of (x - a^i)
        nxt = [0] * (len(gen) + 1)
        for j, g in enumerate(gen):
            nxt[j] ^= g
            if g:
                nxt[j + 1] ^= _GF_EXP[_GF_LOG[g] + i]
        gen = nxt
    rem = list(data) + [0] * n
    for i in range(len(data)):
        c = rem[i]
        if c:
            for j in range(1, len(gen)):
                if gen[j]:
                    rem[i + j] ^= _GF_EXP[_GF_LOG[gen[j]] + _GF_LOG[c]]
    return rem[len(data):]


def qr_matrix(text: str) -> list:
    """QR code for text as a list of rows (True = dark)."""
    data = text.encode("utf-8")
    for ver in range(1, 11):
        ec_n, groups = _QR_M[ver]
        cap = sum(nb * dc for nb, dc in groups)
        cbits = 8 if ver < 10 else 16
        if 4 + cbits + 8 * len(data) <= cap * 8:
            break
    else:
        raise ValueError("text too long for a QR code")
    bits = [0, 1, 0, 0] + [(len(data) >> i) & 1 for i in range(cbits - 1, -1, -1)]
    for b in data:
        bits += [(b >> i) & 1 for i in range(7, -1, -1)]
    bits += [0] * min(4, cap * 8 - len(bits))
    bits += [0] * (-len(bits) % 8)
    cw = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = 0xEC
    while len(cw) < cap:
        cw.append(pad)
        pad ^= 0xEC ^ 0x11
    blocks, pos = [], 0
    for nb, dc in groups:
        for _ in range(nb):
            blocks.append(cw[pos:pos + dc])
            pos += dc
    ecs = [_rs_ec(b, ec_n) for b in blocks]
    final = [b[i] for i in range(max(map(len, blocks))) for b in blocks if i < len(b)]
    final += [e[i] for i in range(ec_n) for e in ecs]

    size = 17 + 4 * ver
    mod = [[False] * size for _ in range(size)]
    fn = [[False] * size for _ in range(size)]

    def put(x, y, dark):
        mod[y][x], fn[y][x] = dark, True

    for i in range(size):                                   # timing patterns
        put(6, i, i % 2 == 0)
        put(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):    # finder patterns + separators
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                if 0 <= cx + dx < size and 0 <= cy + dy < size:
                    put(cx + dx, cy + dy, max(abs(dx), abs(dy)) not in (2, 4))
    al = _QR_ALIGN[ver]
    for i, ax in enumerate(al):                             # alignment patterns
        for j, ay in enumerate(al):
            if (i, j) in ((0, 0), (0, len(al) - 1), (len(al) - 1, 0)):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    put(ax + dx, ay + dy, max(abs(dx), abs(dy)) != 1)

    def format_bits(mask):
        d = (0 << 3) | mask                                 # level M = 00
        r = d
        for _ in range(10):
            r = (r << 1) ^ ((r >> 9) * 0x537)
        b = ((d << 10) | r) ^ 0x5412
        g = lambda i: (b >> i) & 1 == 1
        for i in range(6):
            put(8, i, g(i))
        put(8, 7, g(6))
        put(8, 8, g(7))
        put(7, 8, g(8))
        for i in range(9, 15):
            put(14 - i, 8, g(i))
        for i in range(8):
            put(size - 1 - i, 8, g(i))
        for i in range(8, 15):
            put(8, size - 15 + i, g(i))
        put(8, size - 8, True)

    format_bits(0)                                          # reserve the format areas
    if ver >= 7:
        r = ver
        for _ in range(12):
            r = (r << 1) ^ ((r >> 11) * 0x1F25)
        b = (ver << 12) | r
        for i in range(18):
            a, c = size - 11 + i % 3, i // 3
            put(a, c, (b >> i) & 1 == 1)
            put(c, a, (b >> i) & 1 == 1)

    i, right = 0, size - 1                                  # data in the zigzag order
    while right >= 1:
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                y = size - 1 - vert if ((right + 1) & 2) == 0 else vert
                if not fn[y][x] and i < len(final) * 8:
                    mod[y][x] = (final[i >> 3] >> (7 - (i & 7))) & 1 == 1
                    i += 1
        right -= 2

    masks = [lambda x, y: (x + y) % 2 == 0, lambda x, y: y % 2 == 0, lambda x, y: x % 3 == 0,
             lambda x, y: (x + y) % 3 == 0, lambda x, y: (x // 3 + y // 2) % 2 == 0,
             lambda x, y: x * y % 2 + x * y % 3 == 0, lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
             lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0]

    def penalty(m):
        p = 0
        lines = m + [list(c) for c in zip(*m)]
        for ln in lines:
            run = 1
            for k in range(1, size + 1):
                if k < size and ln[k] == ln[k - 1]:
                    run += 1
                else:
                    if run >= 5:
                        p += run - 2
                    run = 1
            s_ = "".join("1" if v else "0" for v in ln)
            p += 40 * (s_.count("10111010000") + s_.count("00001011101"))
        for y in range(size - 1):
            for x in range(size - 1):
                if m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                    p += 3
        dark = sum(map(sum, m))
        p += 10 * (abs(dark * 20 - size * size * 10) // (size * size))
        return p

    best = None
    for k, mf in enumerate(masks):
        format_bits(k)
        m = [[mod[y][x] ^ (not fn[y][x] and mf(x, y)) for x in range(size)] for y in range(size)]
        sc = penalty(m)
        if best is None or sc < best[0]:
            best = (sc, m)
    return best[1]


def qr_svg(text: str) -> str:
    m = qr_matrix(text)
    n, q = len(m), 4                                        # 4 modules of quiet zone
    path = "".join(f"M{x + q},{y + q}h1v1h-1z" for y, row in enumerate(m) for x, v in enumerate(row) if v)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n + 2 * q} {n + 2 * q}" '
            f'shape-rendering="crispEdges"><rect width="100%" height="100%" fill="#fff"/>'
            f'<path d="{path}" fill="#000"/></svg>')


# ============================================================ HTTP server ==
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"{APP}/{VERSION}"

    def log_message(self, fmt, *args):  # stil
        pass

    # ---------------------------------------------------------------- util --
    def is_media(self) -> bool:
        return urllib.parse.urlparse(self.path).path.startswith("/m/")

    def cors(self):
        # Only the media URLs (fetched by the Chromecast's web receiver) need CORS; the API never does.
        if not self.is_media():
            return
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Range, Accept-Encoding")
        self.send_header("Access-Control-Expose-Headers", "Content-Length, Content-Range, Accept-Ranges")

    def reply(self, code, body: bytes = b"", ctype="application/json; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.cors()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, obj, code=200):
        self.reply(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def host_ok(self) -> bool:
        """Block DNS rebinding: only accept requests addressed to an IP address or 'localhost',
        never to a domain name that a web page could point at this computer."""
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):
            host = host[1:host.find("]")] if "]" in host else ""
        elif host.count(":") == 1:
            host = host.split(":")[0]
        if host == "localhost":
            return True
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            return False

    def authorized(self) -> bool:
        """Every API call needs the secret key, also from this computer itself."""
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        key = self.headers.get("X-Key") or (q.get("k") or [""])[0]
        return bool(key) and secrets.compare_digest(key, ST.cfg["token"])

    def body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8") or "{}")

    # -------------------------------------------------------------- routes --
    def do_OPTIONS(self):
        if not self.host_ok() or not self.is_media():
            return self.reply(403, b"", "text/plain")
        self.send_response(204)
        self.cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if not self.host_ok():
            return self.reply(403, b"Bad host", "text/plain")
        try:
            if path.startswith("/m/"):
                return self.media_route(path)
            if path == "/api/ping":
                return self.json({"app": APP, "version": VERSION, "ui_active": time.time() - ST.last_ui < 4})
            if path in ("/", "/index.html"):   # static page without secrets; the key lives in the browser tab
                ST.last_ui = time.time()
                return self.reply(200, UI_HTML.encode("utf-8"), "text/html; charset=utf-8")
            if not self.authorized():
                return self.reply(403, b"No access", "text/plain")
            if path == "/api/state":
                ST.last_ui = time.time()
                return self.json(api_state())
            if path == "/api/qr.svg":     # QR code of the phone link (shown on the PC only)
                lan = local_ip_for("8.8.8.8")    # only picks the network card; nothing is sent
                return self.reply(200, qr_svg(f"http://{lan}:{ST.port}/?k={ST.cfg['token']}").encode(),
                                  "image/svg+xml")
            if path == "/api/browse":
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                return self.json(browse((q.get("path") or [""])[0], (q.get("kind") or ["video"])[0]))
            return self.reply(404, b"not found", "text/plain")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as e:
            log.exception("GET %s", path)
            try:
                self.json({"error": str(e)}, 500)
            except Exception:
                pass

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if not self.host_ok() or not self.authorized():
            return self.reply(403, b"No access", "text/plain")
        ST.last_ui = time.time()
        try:
            b = self.body()
            res = api_post(path, b)
            return self.json(res if res is not None else {"ok": True})
        except Exception as e:
            log.warning("POST %s: %s", path, e)
            return self.json({"error": str(e)}, 400)

    # --------------------------------------------------------------- media --
    def media_route(self, path: str):
        parts = path.split("/")  # ['', 'm', sid, name]
        if len(parts) < 4 or not secrets.compare_digest(parts[2], ST.sid) or not ST.session:
            return self.reply(404, b"", "text/plain")
        name = parts[3]
        s = ST.session
        s["hits"] += 1
        ST.last_media = time.time()
        if name == "t" and len(parts) >= 6:   # /m/<sid>/t/<gen>/<k>.vtt : one of the delay tracks
            text = "WEBVTT\n"
            try:
                gen, k = int(parts[4]), int(parts[5].split(".")[0])
            except ValueError:
                return self.reply(404, b"", "text/plain")
            if gen == s["gen"]:
                s["fetched"].add(k)
                slot = s["slots"].get(k)
                if slot:
                    sub, offset = slot
                    text = render_vtt(s["media"].cues(sub), offset - s["start"], s.get("sub_ratio", 1.0))
                if k == s["active"] or len(s["fetched"]) == len(s["slots"]):
                    log.info("Chromecast fetched subtitle track %d (%d/%d tracks fetched)", k,
                             len(s["fetched"]), len(s["slots"]))
            return self.reply(200, text.encode("utf-8"), "text/vtt; charset=utf-8")
        if name == "h" and len(parts) >= 6:     # /m/<sid>/h/<gen>/<file> : HLS
            return self.serve_hls(parts[4], parts[5])
        if name.startswith("direct"):
            return self.serve_file(s["media"].src)
        if name == "stream.mp4":
            return self.serve_stream()
        return self.reply(404, b"", "text/plain")

    def serve_hls(self, gen: str, f: str):
        prod = ST.hls
        if not prod or str(prod.gen) != gen:
            return self.reply(404, b"", "text/plain")
        prod.hits += 1
        m3u = "application/vnd.apple.mpegurl"
        if f == "master.m3u8":
            prod.fetch("master")
            return self.reply(200, prod.master().encode(), m3u)
        if f == "video.m3u8":
            prod.fetch("video")
            return self.reply(200, prod.video_playlist().encode(), m3u)
        if f == "init.mp4" and prod.init:
            prod.fetch("init")
            return self.reply(200, prod.init, "video/mp4")
        mm = re.fullmatch(r"seg(\d+)\.m4s", f)
        if mm:
            path = prod.segment(int(mm.group(1)))
            if not path:
                return self.reply(404, b"", "text/plain")
            prod.seg_hits += 1
            prod.fetch("seg")
            try:
                data = path.read_bytes()
            except OSError:
                return self.reply(404, b"", "text/plain")
            return self.reply(200, data, "video/mp4")
        mm = re.fullmatch(r"sub(\d+)\.m3u8", f)
        if mm and int(mm.group(1)) in ST.session.get("hls_slots", {}):
            first = not prod.fetched.get("subpl")
            prod.fetch("subpl")
            pl = prod.sub_playlist(int(mm.group(1)))
            if first:
                sub = ST.session.get("sub") or {}
                log.info("HLS: subtitle playlist has %d pieces (read up to %.1f s); track: %s, language %s, codec %s",
                         pl.count("#EXTINF"), prod.sub_covered(), sub.get("label") or sub.get("id"),
                         sub.get("lang") or "-", sub.get("codec") or "-")
            return self.reply(200, pl.encode(), m3u)
        mm = re.fullmatch(r"k(\d+)_(\d+)\.vtt", f)
        if mm:
            slot = ST.session.get("hls_slots", {}).get(int(mm.group(1)))
            if slot:
                prod.fetch("subseg")
                return self.reply(200, prod.sub_segment(slot[1], int(mm.group(2))).encode("utf-8"),
                                  "text/vtt; charset=utf-8")
        return self.reply(404, b"", "text/plain")

    def serve_file(self, fpath: str):
        size = os.path.getsize(fpath)
        ctype = mimetypes.guess_type(fpath)[0] or "video/mp4"
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        code = 200
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    if m.group(2):
                        end = min(int(m.group(2)), size - 1)
                elif m.group(2):
                    start = max(0, size - int(m.group(2)))
                if start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.cors()
                    self.end_headers()
                    return
                code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.cors()
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(fpath, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def serve_stream(self):
        s = ST.session
        m = s["media"]
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Cache-Control", "no-store")
        self.cors()
        self.end_headers()
        if self.command == "HEAD":
            self.wfile.write(b"0\r\n\r\n")
            return
        ST.kill_proc()  # only one ffmpeg may run at a time
        cmd = m.ffmpeg_cmd(s["plan"], s["start"], s["sub"])
        log.info("ffmpeg: %s", " ".join(cmd))
        errf = tempfile.TemporaryFile()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf, stdin=subprocess.DEVNULL,
                                bufsize=0, **POPEN_KW)
        with ST.proc_lock:
            ST.proc = proc
        sent = 0
        try:
            while True:
                chunk = proc.stdout.read(256 * 1024)
                if not chunk:
                    break
                self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                sent += len(chunk)
            self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            errf.seek(0)
            err = errf.read().decode("utf-8", "replace").strip()
            errf.close()
            if err:
                log.warning("ffmpeg reports: %s", err[-800:])
            log.info("stream stopped after %.1f MB", sent / 1e6)


# ================================================================= API ==
def api_state() -> dict:
    st = ST.status()
    dev_list = ST.devices.list()
    dev = ST.cfg["device"]
    if dev not in [d["id"] for d in dev_list]:
        dev = dev_list[0]["id"] if dev_list else None
    lan = local_ip_for("8.8.8.8")
    return {
        "app": APP, "version": VERSION, "devices": dev_list, "device": dev,
        "device_error": ST.devices.error, "ffmpeg": bool(FFMPEG and FFPROBE),
        "opening": ST.opening,
        "busy": ST.busy or (f"Reading subtitles… {int(ST.busy_sub.get('progress', 0) * 100)}%" if ST.busy_sub else None),
        "settings": {"compat": ST.cfg["compat"], "sub_scale": ST.cfg["sub_scale"], "sub_bg": ST.cfg["sub_bg"],
                     "stremio_push": ST.cfg["stremio_push"], "sub_langs": ST.cfg["sub_langs"]},
        "stremio": {"linked": ST.stremio.linked, "user": ST.cfg["stremio_user"]},
        "recent": ST.cfg["recent"][:RECENT_MAX], "media_src": ST.media.src if ST.media else None, "error": ST.error,
        "remote_url": f"http://{lan}:{ST.port}/?k={ST.cfg['token']}", "native_picker": native_picker_available(),
        **st,
    }


def api_post(path: str, b: dict):
    if path == "/api/open":
        ST.open(b.get("src", ""))
        return ST.media_info(b.get("device") or ST.cfg["device"])
    if path == "/api/info":
        return ST.media_info(b.get("device"), b.get("audio"), b.get("sub", "auto"))
    if path == "/api/add_sub":
        if not ST.media:
            raise RuntimeError("Choose a video first.")
        p = b.get("path", "").strip().strip('"')
        if not Path(p).is_file():
            raise RuntimeError("Subtitle file not found.")
        sub = ST.media.add_external(p)
        ST.media.cues(sub)  # test right away whether it is readable
        return ST.media_info(b.get("device"), b.get("audio"), sub["id"])
    if path == "/api/online_search":
        return {"results": online_search(b.get("query", "").strip(), b.get("season"), b.get("episode"))}
    if path == "/api/online_subs":
        ref = (ST.media.file_name or ST.media.title) if ST.media else ""
        return {"subs": online_subs(b.get("id"), b.get("type"), b.get("season"), b.get("episode"), ref, ST.cfg["sub_langs"])}
    if path == "/api/add_online_sub":
        if not ST.media:
            raise RuntimeError("Choose a video first.")
        url = b.get("url", "")
        if not url.startswith(("https://", "http://")):
            raise RuntimeError("Invalid link.")
        sub = ST.media.add_online(url, b.get("label", "subtitle"), b.get("lang"))
        return ST.media_info(b.get("device"), b.get("audio"), sub["id"])
    if path == "/api/live":
        ST.live_change(b.get("audio"), b.get("sub") or None)
        return None
    if path == "/api/stremio_login":
        ST.stremio.login(b.get("email", "").strip(), b.get("password", ""))
        if ST.media and not ST.media.stremio:
            try:
                ST.media.stremio = ST.stremio.match(ST.media.file_name or ST.media.title)
            except Exception as e:
                log.warning("Stremio: %s", e)
        return None
    if path == "/api/stremio_logout":
        ST.stremio.logout()
        return None
    if path == "/api/switch_device":
        return {"moved": ST.switch_device(b.get("device", ""))}
    if path == "/api/play":
        ST.play(b.get("device"), b.get("audio"), b.get("sub") or None, float(b.get("start") or 0))
        return None
    if path == "/api/sub_lines":
        return ST.sub_lines(b.get("q", ""))
    if path == "/api/control":
        ST.control(b.get("action", ""), b.get("value"))
        return None
    if path == "/api/settings":
        for k in ("compat", "sub_scale", "sub_bg", "app_window", "stremio_push"):
            if k in b:
                ST.cfg[k] = b[k]
        if "sub_langs" in b:
            langs = parse_lang_list(b["sub_langs"])
            ST.cfg["sub_langs"] = langs or None   # empty = back to the system language
        return None
    if path == "/api/add_host":
        ST.devices.add_host(b.get("host", ""))
        time.sleep(2.5)
        return None
    if path == "/api/forget_recent":
        ST.cfg["recent"] = [r for r in ST.cfg["recent"] if r.get("src") != b.get("src")]
        return None
    if path == "/api/pick":
        return {"path": native_pick(b.get("kind", "video"))}
    if path == "/api/quit":
        threading.Thread(target=shutdown, daemon=True).start()
        return None
    raise RuntimeError("unknown API")


def user_dir(kind: str, fallback: str) -> Path:
    """The user's own Videos/Downloads/Desktop folder, also when its name is translated (Linux: xdg-user-dir)."""
    home = Path.home()
    if not IS_WIN and shutil.which("xdg-user-dir"):
        try:
            out = subprocess.run(["xdg-user-dir", kind], capture_output=True, text=True, timeout=3).stdout.strip()
            if out and Path(out) != home:
                return Path(out)
        except Exception:
            pass
    return home / fallback


def browse_roots() -> list:
    """Folders the built-in file browser may show: your home folder and removable/extra drives.
    System folders stay out of reach; a path outside these can still be pasted into the text box."""
    roots = [Path.home()]
    if IS_WIN:
        sysdrive = (os.environ.get("SystemDrive") or "C:").upper()
        roots += [Path(f"{d}:\\") for d in string.ascii_uppercase
                  if f"{d}:" != sysdrive and os.path.exists(f"{d}:\\")]
    else:
        roots += [Path(p) for p in ("/media", "/mnt", "/run/media") if os.path.isdir(p)]
    return roots


def browse_allowed(p: Path) -> bool:
    try:
        rp = p.resolve()
    except OSError:
        return False
    for r in browse_roots():
        try:
            rp.relative_to(r.resolve())
            return True
        except (ValueError, OSError):
            continue
    return False


def browse(path: str, kind: str) -> dict:
    exts = SUB_EXT if kind == "sub" else VIDEO_EXT
    home = Path.home()
    videos = user_dir("VIDEOS", "Videos")
    places = []
    for name, p in (("Home", home), ("Videos", videos), ("Downloads", user_dir("DOWNLOAD", "Downloads")),
                    ("Desktop", user_dir("DESKTOP", "Desktop"))):
        if p.is_dir() and str(p) not in [x["path"] for x in places]:
            places.append({"name": name, "path": str(p)})
    for r in browse_roots()[1:]:
        places.append({"name": f"Drive {str(r)[:2]}" if IS_WIN else str(r), "path": str(r)})
    if not path:
        start = ST.media.src if (ST.media and not ST.media.url) else ""
        path = str(Path(start).parent) if start else str(videos if videos.is_dir() else home)
    p = Path(path)
    if not browse_allowed(p):
        p = home
    entries = []
    try:
        for e in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            if e.name.startswith(".") or e.name.startswith("$"):
                continue
            try:
                if e.is_dir():
                    entries.append({"name": e.name, "path": str(e), "dir": True})
                elif e.suffix.lower() in exts:
                    entries.append({"name": e.name, "path": str(e), "dir": False,
                                    "size": e.stat().st_size})
            except OSError:
                continue
    except OSError as e:
        return {"path": str(p), "parent": str(p.parent), "entries": [], "places": places, "error": str(e)}
    parent = str(p.parent) if p.parent != p and browse_allowed(p.parent) else None
    return {"path": str(p), "parent": parent, "entries": entries, "places": places}


# ----------------------------------------------------------- native picker --
_tk_ok = None


def native_picker_available() -> bool:
    global _tk_ok
    if _tk_ok is None:
        try:
            import importlib.util
            _tk_ok = importlib.util.find_spec("tkinter") is not None and (IS_WIN or bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")))
        except Exception:
            _tk_ok = False
    return bool(_tk_ok)


def native_pick(kind: str) -> str:
    if not native_picker_available():
        return ""
    fd, out = tempfile.mkstemp(suffix=".txt")
    os.close(fd)
    try:
        start = ""
        if ST.media and not ST.media.url:
            start = str(Path(ST.media.src).parent)
        exe = sys.executable
        subprocess.run([exe, str(Path(__file__).resolve()), "--pick", kind, out, start], timeout=600, **POPEN_KW)
        return Path(out).read_text("utf-8").strip()
    except Exception as e:
        log.warning("picker: %s", e)
        return ""
    finally:
        try:
            os.unlink(out)
        except OSError:
            pass


def picker_main(kind: str, out: str, start: str):
    import tkinter as tk
    from tkinter import filedialog
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    if kind == "sub":
        types = [("Subtitles", " ".join("*" + e for e in sorted(SUB_EXT))), ("All files", "*.*")]
        title = "Choose a subtitle file"
    else:
        types = [("Videos", " ".join("*" + e for e in sorted(VIDEO_EXT))), ("All files", "*.*")]
        title = "Choose a video to cast"
    p = filedialog.askopenfilename(title=title, filetypes=types, initialdir=start or str(Path.home()), parent=root)
    root.destroy()
    Path(out).write_text(p or "", "utf-8")


# ================================================================ startup ==
def shutdown():
    time.sleep(0.3)
    log.info("quitting")
    try:
        if ST.session:
            ST._sync_out()
            ST.kill_proc()
    finally:
        os._exit(0)


def watchdog():
    """Quit by itself when the app is not used for a long time (no zombie process)."""
    while True:
        time.sleep(60)
        idle_ui = time.time() - ST.last_ui
        playing = False
        if ST.session:
            try:
                playing = ST.cast().media_controller.status.player_state in ("PLAYING", "BUFFERING", "PAUSED")
            except Exception:
                pass
        if idle_ui > 1800 and not playing and time.time() - ST.last_media > 1800:
            log.info("30 min not used -> quitting")
            shutdown()


def find_running():
    for port in range(BASE_PORT, BASE_PORT + 10):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=0.7) as r:
                d = json.loads(r.read())
                if d.get("app") == APP:
                    return port, bool(d.get("ui_active"))
        except Exception:
            continue
    return None


def open_ui(port: int):
    cfg = ST.cfg if ST else Config()
    url = f"http://127.0.0.1:{port}/?k={cfg['token']}"
    if cfg["app_window"]:
        cands = []
        if IS_WIN:
            for base in (os.environ.get("ProgramFiles(x86)", ""), os.environ.get("ProgramFiles", ""),
                         os.environ.get("LOCALAPPDATA", "")):
                if base:
                    cands += [Path(base) / "Microsoft/Edge/Application/msedge.exe",
                              Path(base) / "Google/Chrome/Application/chrome.exe"]
            cands = [str(c) for c in cands if c.is_file()]
        else:
            cands = [p for p in (shutil.which(n) for n in ("google-chrome", "chromium", "chromium-browser",
                                                             "microsoft-edge", "brave-browser")) if p]
        if cands:
            try:
                kw = dict(POPEN_KW) if IS_WIN else {"start_new_session": True}
                subprocess.Popen([cands[0], f"--app={url}", "--window-size=560,900"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
                return
            except Exception:
                pass
    if not IS_WIN and shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    else:
        webbrowser.open(url)


def main():
    global ST
    args = sys.argv[1:]
    if args[:1] == ["--pick"]:
        picker_main(args[1], args[2], args[3] if len(args) > 3 else "")
        return
    no_browser = "--no-browser" in args
    args = [a for a in args if not a.startswith("--")]
    src = args[0] if args else None

    running = find_running()
    if running:  # already running: pass the file on and show the window (if it is not open yet)
        port, ui_active = running
        if src:
            if not is_url(src):
                src = str(Path(src).resolve())
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/open", data=json.dumps({"src": src}).encode(),
                                         headers={"Content-Type": "application/json", "X-Key": Config()["token"]})
            try:
                urllib.request.urlopen(req, timeout=120).read()
            except Exception as e:
                log.warning("passing on failed: %s", e)
        if not no_browser and not ui_active:
            open_ui(port)
        return

    start_file_log()
    ST = State()
    server = None
    for port in range(BASE_PORT, BASE_PORT + 10):
        try:
            server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
            break
        except OSError:
            continue
    if server is None:
        log.error("No free port found")
        sys.exit(1)
    server.daemon_threads = True
    ST.port = port
    ST.server = server
    log.info("%s %s running on http://127.0.0.1:%d  (ffmpeg: %s)", APP, VERSION, port, FFMPEG)
    threading.Thread(target=ffmpeg_caps, daemon=True).start() if FFMPEG else None
    threading.Thread(target=watchdog, daemon=True).start()
    if src:
        def _open():
            try:
                ST.open(src)
            except Exception as e:
                ST.error = str(e)
                log.warning("opening: %s", e)
        threading.Thread(target=_open, daemon=True).start()
    if not no_browser:
        threading.Timer(0.4, open_ui, args=(port,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        ST.kill_proc()


# ===================================================================== UI ==
UI_HTML = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SubCast</title>
<style>
:root{--bg:#0f1115;--card:#181b22;--line:#262a33;--txt:#e8eaef;--mut:#9aa1ad;--acc:#4f8cff;--ok:#3ecf8e;--warn:#f5b84b;--bad:#ff6b6b}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--txt);font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:560px;margin:0 auto;padding:16px}
h1{font-size:20px;margin:4px 0 14px;display:flex;align-items:center;gap:8px}h1 small{color:var(--mut);font-weight:400;font-size:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px;margin-bottom:12px}
.card h2{font-size:12px;text-transform:uppercase;letter-spacing:.06em;color:var(--mut);margin:0 0 10px;font-weight:600}
.card .head{cursor:pointer;user-select:none}
.card h2.head::before,.card .head h2::before{content:"▾ ";display:inline-block;width:1.1em}
.card.collapsed h2.head::before,.card.collapsed .head h2::before{content:"▸ "}
.card.collapsed>:not(.head){display:none!important}
.card.collapsed h2.head,.card.collapsed .head h2{margin-bottom:0}
.row{display:flex;gap:8px;align-items:center}.row>*{min-width:0}.grow{flex:1}
select,input[type=text]{width:100%;background:#0f1218;color:var(--txt);border:1px solid var(--line);border-radius:10px;padding:10px;font:inherit}
button{background:#232833;color:var(--txt);border:1px solid var(--line);border-radius:10px;padding:10px 12px;font:inherit;cursor:pointer;white-space:nowrap}
button:hover{border-color:#3a404c}button:disabled{opacity:.45;cursor:default}
button.primary{background:var(--acc);border-color:var(--acc);color:#fff;font-weight:600}
button.big{width:100%;padding:14px;font-size:16px}
.muted{color:var(--mut);font-size:13px}.err{color:var(--bad);font-size:14px;margin-top:8px}
.badge{display:inline-block;font-size:12px;padding:2px 8px;border-radius:99px;background:#232833;color:var(--mut);margin:2px 4px 2px 0}
.plan{border-left:3px solid var(--ok);padding:6px 10px;margin:10px 0;background:#13171e;border-radius:6px;font-size:14px}
.plan.remux{border-color:var(--acc)}.plan.transcode{border-color:var(--warn)}
label.f{display:block;font-size:12px;color:var(--mut);margin:10px 0 4px}
.recent .ri{display:flex;gap:6px;margin-top:6px}.recent .go{flex:1;min-width:0;text-align:left;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;background:#141820}.recent .rm{flex:none;background:#141820;padding-left:12px;padding-right:12px}
#qr{display:block;width:150px;height:150px;margin-top:8px;border-radius:6px}
.bar{height:8px;background:#262a33;border-radius:99px;position:relative;cursor:pointer;margin:12px 0 6px}
.bar>i{position:absolute;left:0;top:0;bottom:0;background:var(--acc);border-radius:99px}
.ctrls{display:flex;gap:6px;justify-content:center;flex-wrap:wrap;margin-top:8px}.ctrls button{min-width:52px}
.ctrls .pp{min-width:72px;font-size:18px}
input[type=range]{width:100%;accent-color:var(--acc)}
.hidden{display:none!important}
.modal{position:fixed;inset:0;background:#000a;display:flex;align-items:center;justify-content:center;padding:12px;z-index:9}
.modal .box{background:var(--card);border:1px solid var(--line);border-radius:14px;width:100%;max-width:640px;max-height:90vh;display:flex;flex-direction:column}
.list{overflow:auto;flex:1;border-top:1px solid var(--line);border-bottom:1px solid var(--line)}
.list div{padding:9px 14px;cursor:pointer;border-bottom:1px solid #1e222a;display:flex;justify-content:space-between;gap:8px}
.list div:hover{background:#1f2430}.list img{width:34px;height:50px;object-fit:cover;border-radius:4px;background:#222;flex:none}
.list .best{color:var(--ok);font-size:12px;white-space:nowrap}.list .d::before{content:"📁 "}.list .f::before{content:"🎬 "}
.places{display:flex;gap:6px;flex-wrap:wrap;padding:10px 14px}.places button{padding:6px 10px;font-size:13px}
.toast{position:fixed;left:50%;bottom:18px;transform:translateX(-50%);background:#2a303c;padding:10px 16px;border-radius:10px;box-shadow:0 6px 24px #0008;max-width:90%;z-index:10}
.spin{display:inline-block;width:14px;height:14px;border:2px solid #fff4;border-top-color:#fff;border-radius:50%;animation:s 1s linear infinite;vertical-align:-2px}
@keyframes s{to{transform:rotate(360deg)}}
.tip{background:#2b2414;border:1px solid #574618;color:#f3d48a;border-radius:10px;padding:10px;font-size:13px;margin-top:10px}
footer{color:var(--mut);font-size:12px;text-align:center;margin:8px 0 20px}
footer a{color:var(--mut)}
</style></head><body><main>
<div class="row" style="align-items:center"><h1 class="grow">📺 SubCast <small id="ver"></small></h1><button id="quit" title="Quit SubCast" style="padding:6px 12px;font-size:13px">⏻ Quit</button></div>

<div class="card" id="cDev">
 <h2 class="head">Chromecast</h2>
 <div class="row"><select id="dev" class="grow"></select><button id="rescan" title="Add a device by IP address">＋ IP</button></div>
 <div id="devmsg" class="muted" style="margin-top:6px"></div>
</div>

<div class="card hidden" id="player">
 <h2 class="head">Now casting</h2>
 <div id="pTitle" style="font-weight:600;word-break:break-word"></div>
 <div id="pending" class="hidden" style="margin-top:8px"><div class="muted" id="pendingTxt"></div><div class="bar" style="cursor:default;margin:6px 0 0"><i id="pendingFill" style="background:var(--ok)"></i></div></div>
 <div class="bar" id="bar"><i id="barFill"></i></div>
 <div class="row muted"><span id="pPos">0:00</span><span class="grow"></span><span id="pState"></span><span class="grow"></span><span id="pDur">0:00</span></div>
 <div class="ctrls">
  <button data-skip="-30">−30s</button><button data-skip="-10">−10s</button>
  <button class="pp primary" id="pp">❚❚</button>
  <button data-skip="10">+10s</button><button data-skip="30">+30s</button>
  <button id="stop" title="Stop">■</button>
 </div>
 <label class="f">🔊 Volume</label><input type="range" id="vol" min="0" max="100">
 <div id="subCtl">
  <label class="f">💬 Subtitles</label>
  <div class="row" style="flex-wrap:wrap">
   <button id="subToggle">On</button>
   <button id="smaller" title="Smaller">A−</button><button id="bigger" title="Bigger">A+</button>
   <button id="bg" title="Black background behind the text">▮ Background</button>
  </div>
  <div class="row" style="margin-top:8px">
   <button data-d="-2">−2</button><button data-d="-0.5">−0.5</button><button data-d="-0.1">−0.1</button>
   <span class="grow" style="text-align:center;cursor:pointer" id="offset" title="Click to reset to 0">0.0 s</span>
   <button data-d="0.1">+0.1</button><button data-d="0.5">+0.5</button><button data-d="2">+2</button>
  </div>
  <div class="muted" style="margin-top:4px">Subtitles too early? Click <b>+</b>. Too late? Click <b>−</b>. Way off? Use <b>🎯 Sync to a line</b>.</div>
  <div class="row" style="margin-top:8px"><button id="syncBtn" class="grow">🎯 Sync to a line</button></div>
 </div>
 <div id="tip" class="tip hidden"></div>
 <div id="pErr" class="err"></div>
</div>

<div class="card" id="pick">
 <h2 class="head">What do you want to watch?</h2>
 <button class="primary big" id="pickBtn">📂 Choose a video</button>
 <div class="row" style="margin-top:10px">
  <input type="text" id="url" class="grow" placeholder="…or paste a file path or stream link">
  <button id="paste" title="Paste">📋</button><button id="go">Open</button>
 </div>
 <div class="recent" id="recent"></div>
</div>

<div class="card hidden" id="media">
 <div class="row head"><h2 class="grow" style="margin:0" id="mediaHead">Ready to cast</h2><button id="other" class="primary" style="padding:6px 12px;font-size:13px">📂 Other video</button></div>
 <div id="title" style="font-weight:600;font-size:16px;margin-top:8px;word-break:break-word"></div>
 <div id="badges"></div>
 <div id="plan" class="plan"></div>
 <label class="f">🔊 Audio</label><select id="audio"></select>
 <label class="f">💬 Subtitles</label>
 <div class="row"><select id="sub" class="grow"></select><button id="subFile" title="Choose a subtitle file on your PC">📂</button></div>
 <button id="osOpen" style="width:100%;margin-top:8px">🌐 Search subtitles online <span class="muted">(like in Stremio)</span></button>
 <div id="blockNote" class="tip hidden">This track is inside the online stream. SubCast reads it along with the video while it plays, so no extra requests go to your debrid service. Lines appear as the stream is read. If your Chromecast cannot play it this way, SubCast switches to the normal stream without these subtitles.</div>
 <div id="slowNote" class="tip hidden">This track is inside the video. To read it the whole video has to come in, which can take a few minutes. You can start watching right away: the subtitles appear by themselves once they are ready. <b>🌐 Search subtitles online</b> is faster.</div>
 <div id="resumeBox" class="hidden" style="margin-top:12px">
  <label class="row" style="gap:8px;cursor:pointer"><input type="checkbox" id="resume" checked> <span>Continue from <b id="resumeAt"></b> <span class="muted" id="resumeSrc"></span></span></label>
 </div>
 <div id="stremioMatch" class="muted" style="margin-top:8px"></div>
 <div style="margin-top:14px"><button class="primary big" id="castBtn">▶ Cast</button></div>
 <div id="liveNote" class="muted hidden" style="margin-top:12px;text-align:center">✓ This is playing now. Changes to audio and subtitles are applied right away.</div>
 <div id="mediaErr" class="err"></div>
</div>

<div class="card collapsed" id="settings" data-default="collapsed">
 <h2 class="head">Settings</h2>
 <label class="row" style="gap:8px;cursor:pointer"><input type="checkbox" id="compat"><span>Compatibility mode <span class="muted">– always convert to H.264. Use this if you still get a black screen.</span></span></label>
 <div style="margin-top:14px;padding-top:12px;border-top:1px solid var(--line)">
  <b>Preferred subtitle languages</b> <span class="muted">– in order of preference, e.g. <i>en, fr</i> or <i>English, French</i>. Leave empty to use your computer's language.</span>
  <div class="row" style="margin-top:8px"><input type="text" id="subLangs" class="grow" placeholder="en"><button id="subLangsSave">Save</button></div>
 </div>
 <div style="margin-top:14px;padding-top:12px;border-top:1px solid var(--line)">
  <b>Stremio account</b> <span class="muted">(optional)</span> <span class="muted">– to take over your watch position from Stremio and write it back</span>
  <div id="stOff" style="margin-top:8px">
   <div class="row" style="flex-wrap:wrap"><input type="text" id="stEmail" placeholder="E-mail address" class="grow" autocomplete="username">
   <input type="password" id="stPass" placeholder="Password" class="grow" autocomplete="current-password"
    style="background:#0f1218;color:var(--txt);border:1px solid var(--line);border-radius:10px;padding:10px;font:inherit">
   <button id="stLogin">Link</button></div>
   <div class="muted" style="margin-top:4px">Your password is not stored: SubCast only keeps the session key Stremio returns.</div>
  </div>
  <div id="stOn" class="hidden" style="margin-top:8px">
   <div class="row"><span class="grow">✓ Linked as <b id="stUser"></b></span><button id="stLogout">Unlink</button></div>
   <label class="row" style="gap:8px;cursor:pointer;margin-top:8px"><input type="checkbox" id="stPush"><span>Also write the watch position back to Stremio <span class="muted">(so "Continue watching" in Stremio is right)</span></span></label>
  </div>
 </div>
 <div class="muted" style="margin-top:10px">📱 Control SubCast from your phone too (same Wi-Fi): scan the code or open <a id="remote" style="color:var(--acc);word-break:break-all" target="_blank"></a></div>
 <img id="qr" class="hidden" alt="QR code of the phone link">
</div>
<footer>SubCast · local videos and streams with subtitles on your Chromecast</footer>
</main>

<div class="modal hidden" id="browser"><div class="box">
 <div class="row" style="padding:12px 14px"><b class="grow" id="bTitle">Choose a video</b><button id="bClose">✕</button></div>
 <div class="places" id="bPlaces"></div>
 <div class="muted" id="bPath" style="padding:0 14px 8px;word-break:break-all"></div>
 <div class="list" id="bList"></div>
 <div class="muted" style="padding:10px 14px">Tip: you can also drop a video on the SubCast icon on your desktop.</div>
</div></div>
<div class="modal hidden" id="osm"><div class="box">
 <div class="row" style="padding:12px 14px"><b class="grow">🌐 Search subtitles online</b><button id="osClose">✕</button></div>
 <div style="padding:0 14px 10px">
  <div class="row"><input type="text" id="osQ" class="grow" placeholder="Title of the film or series">
   <input type="text" id="osS" placeholder="S" title="Season" style="width:48px;text-align:center"><input type="text" id="osE" placeholder="E" title="Episode" style="width:48px;text-align:center">
   <button class="primary" id="osGo">Search</button></div>
  <div class="muted" style="margin-top:6px" id="osHint">For a series: fill in season (S) and episode (E). Source: OpenSubtitles via Stremio.</div>
 </div>
 <div class="list" id="osList"></div>
</div></div>
<div class="modal hidden" id="syncm"><div class="box">
 <div class="row" style="padding:12px 14px"><b class="grow">🎯 Sync to a line</b><button id="syClose">✕</button></div>
 <div style="padding:0 14px 10px">
  <div class="muted">The video is paused. Find the line that is spoken <b>right now</b> (or the last one you heard) and click it: all subtitles move so that this line starts here. Do it once more much later in the film to also fix subtitles that slowly drift apart.</div>
  <div class="row" style="margin-top:8px"><input type="text" id="syQ" class="grow" placeholder="Search a few words from the line…"></div>
 </div>
 <div class="list" id="syList"></div>
</div></div>
<div class="toast hidden" id="toast"></div>

<script>
const K=new URLSearchParams(location.search).get('k')||sessionStorage.getItem('k')||'';
if(K){sessionStorage.setItem('k',K);if(location.search)history.replaceState(null,'',location.pathname)}  // keep the key out of the address bar and history
const LOCAL=['127.0.0.1','localhost','[::1]'].includes(location.hostname);
const $=id=>document.getElementById(id);
let S={},M=null,busyCast=false,dragging=false,sticky=false,skipped=null,shownErr=null,shownPendErr=null,liveSyncDone=false,delayTimer=null,delayAcc=0,delayShown=0;
async function api(path,body){
 const r=await fetch(path,{method:body===undefined?'GET':'POST',headers:{'Content-Type':'application/json','X-Key':K},body:body===undefined?undefined:JSON.stringify(body)});
 const j=await r.json().catch(()=>({error:'Invalid answer'}));
 if(!r.ok||j.error) throw new Error(r.status===403?'403 No access':(j.error||('Error '+r.status)));
 return j;
}
function toast(t,ms=3500){const e=$('toast');e.innerHTML=t;e.classList.remove('hidden');clearTimeout(e._t);if(ms)e._t=setTimeout(()=>e.classList.add('hidden'),ms)}
function fmt(t){t=Math.max(0,Math.floor(t||0));const h=Math.floor(t/3600),m=Math.floor(t%3600/60),s=t%60;return(h?h+':'+String(m).padStart(2,'0'):m)+':'+String(s).padStart(2,'0')}
function esc(s){return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}

async function refresh(){
 try{S=await api('/api/state')}catch(e){$('devmsg').textContent=/403/.test(e.message)||!K?'No access: open SubCast from its own window, or scan the QR code again.':'SubCast no longer responds. Start the program again.';return}
 $('ver').textContent='v'+S.version;
 const sel=$('dev'),cur=sel.value||S.device;
 const opts=S.devices.map(d=>`<option value="${esc(d.id)}">${esc(d.name)}${d.model?' – '+esc(d.model):''}</option>`).join('');
 if(sel._o!==opts){sel.innerHTML=opts||'<option value="">Searching for Chromecasts…</option>';sel._o=opts;if(cur)sel.value=cur;if(!sel.value&&S.device)sel.value=S.device}
 $('devmsg').innerHTML=S.device_error?'<span class="err">'+esc(S.device_error)+'</span>':
   (S.devices.length?'':'Nothing found yet… Same Wi-Fi? If it takes long, add the IP address via ＋ IP (in the Google Home app → device → settings → device information).');
 if(!S.ffmpeg)$('devmsg').innerHTML+='<div class="err">ffmpeg not found – run the installer again.</div>';
 $('remote').textContent=S.remote_url;$('remote').href=S.remote_url;
 $('compat').checked=!!S.settings.compat;
 $('stOff').classList.toggle('hidden',S.stremio.linked);$('stOn').classList.toggle('hidden',!S.stremio.linked);
 $('stUser').textContent=S.stremio.user||'';if(document.activeElement!==$('subLangs'))$('subLangs').value=(S.settings.sub_langs||[]).join(', ');if(document.activeElement!==$('stPush'))$('stPush').checked=!!S.settings.stremio_push;
 const rh=(S.recent||[]).length?'<label class="f">Recent</label>'+S.recent.map((r,i)=>`<div class="ri"><button class="go" data-i="${i}" title="${esc(r.src)}">${/^[a-z]+:\/\//i.test(r.src)?'🔗':'🎬'} ${esc(r.title)}</button><button class="rm" data-rm="${i}" title="Remove from the list">✕</button></div>`).join(''):'';
 if($('recent').innerHTML!==rh)$('recent').innerHTML=rh;
 if(LOCAL&&!$('qr').src){$('qr').src='/api/qr.svg?k='+encodeURIComponent(K);$('qr').classList.remove('hidden')}
 if(S.media_src&&S.media_src!==(M&&M.src)&&S.media_src!==skipped&&!S.opening){loadInfo()}
 const bt=S.busy||(S.opening&&!M?'Analysing the video…':'');
 if(bt){toast('<span class="spin"></span> '+esc(bt),0);sticky=true}else if(sticky){$('toast').classList.add('hidden');sticky=false}
 if(S.error&&S.error!==shownErr){shownErr=S.error;toast('❌ '+esc(S.error),8000)}
 renderPlayer();
}
function isLive(){const p=S.playing;return !!(p&&M&&p.src===M.src&&p.state&&p.state!=='IDLE'&&p.state!=='ERROR')}
function updLive(){
 const live=isLive();
 $('castBtn').classList.toggle('hidden',live);$('liveNote').classList.toggle('hidden',!live);
 $('mediaHead').textContent=live?'Audio & subtitles':'Ready to cast';
 if(live){$('resumeBox').classList.add('hidden');
  if(!liveSyncDone&&S.playing){liveSyncDone=true;if(S.playing.sub!==undefined)$('sub').value=S.playing.sub||'';if(S.playing.audio!=null)$('audio').value=S.playing.audio;updSlow()}}
 else liveSyncDone=false;
 if(!live&&M&&!busyCast)$('castBtn').textContent='▶ Cast to '+($('dev').selectedOptions[0]?.textContent.split(' – ')[0]||'Chromecast');
}
function renderPlayer(){
 const p=S.playing,box=$('player');
 updLive();
 if(!p){box.classList.add('hidden');return}
 box.classList.remove('hidden');
 if(p.state==='ERROR'){$('pErr').textContent=p.error;return}
 $('pErr').textContent='';
 $('pTitle').textContent=p.title;
 const pe=$('pending');
 if(p.pending_sub){pe.classList.remove('hidden');const pc=Math.round(p.pending_sub.progress*100);
  $('pendingTxt').textContent='💬 Reading subtitles from the stream… '+pc+'% – they appear by themselves.';$('pendingFill').style.width=pc+'%'}
 else pe.classList.add('hidden');
 if(p.pending_error&&p.pending_error!==shownPendErr){shownPendErr=p.pending_error;toast('❌ Subtitles: '+esc(p.pending_error),9000)}
 if(!dragging){$('barFill').style.width=(p.duration?Math.min(100,p.position/p.duration*100):0)+'%'}
 $('pPos').textContent=fmt(p.position);$('pDur').textContent=p.duration?fmt(p.duration):'live';
 const names={PLAYING:'▶ playing',PAUSED:'❚❚ paused',BUFFERING:'loading…',IDLE:'■ stopped',UNKNOWN:'…'};
 $('pState').textContent=names[p.state]||p.state;
 updLive();
 $('pp').textContent=p.state==='PAUSED'||p.state==='IDLE'?'▶':'❚❚';
 if(p.volume!=null&&document.activeElement!==$('vol'))$('vol').value=Math.round(p.volume*100);
 $('subCtl').classList.toggle('hidden',!p.has_sub);
 $('subToggle').textContent=p.sub_on?'💬 On':'💬 Off';
 if(!delayTimer)showOffset(p.sub_offset,p.sub_ratio);
 $('bg').classList.toggle('primary',!!S.settings.sub_bg);
 const tip=$('tip');
 if(p.no_contact){tip.innerHTML='⚠️ The Chromecast does not fetch the video. Usually the <b>firewall</b> blocks SubCast, or your network is set to <b>Public</b>. Run the installer again (firewall rule) or set your network to <b>Private</b>.';tip.classList.remove('hidden')}
 else if(p.state==='IDLE'&&p.idle_reason==='ERROR'){tip.innerHTML='⚠️ The Chromecast could not play this video. Turn on <b>Compatibility mode</b> and try again.';tip.classList.remove('hidden')}
 else tip.classList.add('hidden');
}
function showMedia(info){
 M=info;$('toast').classList.add('hidden');
 $('pick').classList.add('hidden');$('media').classList.remove('hidden');
 $('title').textContent=info.title;
 $('badges').innerHTML=[info.video,info.duration?fmt(info.duration):'',info.url?'stream':'' ].filter(Boolean).map(b=>`<span class="badge">${esc(b)}</span>`).join('');
 $('audio').innerHTML=info.audios.length?info.audios.map(a=>`<option value="${a.index}">${esc(a.label)}</option>`).join(''):'<option value="">(no audio)</option>';
 if(info.audio!=null)$('audio').value=info.audio;
 $('sub').innerHTML='<option value="">No subtitles</option>'+info.subs.map(s=>`<option value="${esc(s.id)}">${esc(s.label)}</option>`).join('');
 $('sub').value=info.sub||'';
 updSlow();
 $('plan').className='plan '+info.plan.mode;
 $('plan').innerHTML=esc(info.plan.human)+(info.plan.notes.length?'<div class="muted" style="margin-top:4px">'+info.plan.notes.map(esc).join(' · ')+'</div>':'');
 const rs=info.resume||{};
 if(rs.pos>0){$('resumeBox').classList.remove('hidden');$('resumeAt').textContent=fmt(rs.pos);$('resumeSrc').textContent=rs.source?'(from '+rs.source+')':''}else $('resumeBox').classList.add('hidden');
 $('stremioMatch').innerHTML=info.stremio?'🔗 Stremio: <b>'+esc(info.stremio.name)+'</b>'+(/:\d+:\d+$/.test(info.stremio.video_id||'')?' · S'+info.stremio.video_id.split(':')[1]+'E'+info.stremio.video_id.split(':')[2]:'')+(S.settings&&S.settings.stremio_push?' – watch position is synced':''):'';
 liveSyncDone=false;updLive();
 $('castBtn').textContent='▶ Cast to '+($('dev').selectedOptions[0]?.textContent.split(' – ')[0]||'Chromecast');
 $('mediaErr').textContent='';
}
async function loadInfo(){try{showMedia(await api('/api/info',{device:$('dev').value,audio:M?num($('audio').value):null,sub:M?$('sub').value:'auto'}))}catch(e){}}
function num(v){return v===''||v==null?null:Number(v)}
async function openSrc(src){
 if(!src)return;skipped=null;
 toast('<span class="spin"></span> Analysing the video…',0);
 try{showMedia(await api('/api/open',{src,device:$('dev').value}))}catch(e){toast('❌ '+esc(e.message),7000)}
}
$('go').onclick=()=>openSrc($('url').value.trim());
$('url').onkeydown=e=>{if(e.key==='Enter')openSrc($('url').value.trim())};
$('paste').onclick=async()=>{try{$('url').value=(await navigator.clipboard.readText()).trim();openSrc($('url').value)}catch(e){toast('Pasting does not work automatically – use Ctrl+V.')}};
$('recent').onclick=async e=>{const b=e.target.closest('button');if(!b)return;
 if(b.dataset.rm!==undefined){try{await api('/api/forget_recent',{src:S.recent[b.dataset.rm].src});refresh()}catch(err){toast('❌ '+esc(err.message),5000)}return}
 openSrc(S.recent[b.dataset.i].src)};
$('other').onclick=()=>{$('media').classList.add('hidden');$('pick').classList.remove('hidden');skipped=M&&M.src;M=null};
async function pickFile(kind){
 if(S.native_picker&&['127.0.0.1','localhost'].includes(location.hostname)){
  try{const r=await api('/api/pick',{kind});if(r.path)return r.path;return null}catch(e){}
 }
 return await webBrowse(kind);
}
$('pickBtn').onclick=async()=>{const p=await pickFile('video');if(p)openSrc(p)};
$('subFile').onclick=async()=>{const p=await pickFile('sub');if(!p)return;
 try{showMedia(await api('/api/add_sub',{path:p,device:$('dev').value,audio:num($('audio').value)}));toast('✅ Subtitles added')}catch(e){toast('❌ '+esc(e.message),6000)}};
async function liveApply(){
 try{toast('<span class="spin"></span> Applying…',0);await api('/api/live',{audio:num($('audio').value),sub:$('sub').value});toast('✅ Applied',1500);setTimeout(refresh,300)}
 catch(e){toast('❌ '+esc(e.message),6000)}
}
$('dev').onchange=async()=>{
 const p=S.playing;
 if(p&&p.state&&p.state!=='IDLE'){
  toast('<span class="spin"></span> Moving playback to '+esc($('dev').selectedOptions[0]?.textContent||'the other Chromecast')+'…',0);
  try{await api('/api/switch_device',{device:$('dev').value});toast('✅ Playing on the other Chromecast',2500)}
  catch(e){toast('❌ '+esc(e.message),6000)}
  await refresh();
 }
 loadInfo();
};
$('audio').onchange=()=>{if(isLive())liveApply();else loadInfo()};
$('sub').onchange=()=>{updSlow();if(isLive())liveApply();else loadInfo()};
function updSlow(){const x=M&&M.subs.find(s=>s.id===$('sub').value);$('slowNote').classList.toggle('hidden',!(x&&x.slow));$('blockNote').classList.toggle('hidden',!(x&&x.live))}

// ---- online subtitles (OpenSubtitles, like Stremio) ----
let osResults=[],osSubs=[],osSel=null;
$('osOpen').onclick=()=>{
 const g=(M&&M.search)||{};
 $('osQ').value=g.query||'';$('osS').value=g.season||'';$('osE').value=g.episode||'';
 $('osm').classList.remove('hidden');$('osList').innerHTML='';
 if($('osQ').value)osSearch();else $('osQ').focus();
};
$('osClose').onclick=()=>$('osm').classList.add('hidden');
let syTimer=null;
async function syLoad(q){
 try{const r=await api('/api/sub_lines',{q});
  if(!r.items.length){$('syList').innerHTML='<div class="muted">'+(q?'No line found with these words.':'No lines near this point yet.')+'</div>';return}
  let near=0,best=1e9;r.items.forEach((x,i)=>{const d=Math.abs(x.shown-r.pos);if(d<best){best=d;near=i}});
  $('syList').innerHTML=r.items.map((x,i)=>`<div data-t="${x.t}" style="justify-content:flex-start;gap:12px${i===near&&!q?';background:#1f2430;box-shadow:inset 3px 0 0 var(--acc)':''}"><span class="muted" style="flex:none;width:58px">${fmt(x.shown)}</span><span>${esc(x.text).replace(/\n/g,'<br>')}</span></div>`).join('');
  if(!q){const el=$('syList').children[near];if(el)el.scrollIntoView({block:'center'})}
 }catch(e){$('syList').innerHTML='<div class="err">'+esc(e.message)+'</div>'}}
$('syncBtn').onclick=async()=>{
 if(S.playing&&S.playing.state==='PLAYING'){try{await api('/api/control',{action:'pause'})}catch(e){}}
 $('syQ').value='';$('syncm').classList.remove('hidden');$('syList').innerHTML='<div class="muted"><span class="spin"></span></div>';
 setTimeout(()=>syLoad(''),400)};
$('syClose').onclick=()=>$('syncm').classList.add('hidden');
$('syQ').oninput=()=>{clearTimeout(syTimer);syTimer=setTimeout(()=>syLoad($('syQ').value),250)};
$('syList').onclick=async e=>{const d=e.target.closest('[data-t]');if(!d)return;
 try{await api('/api/control',{action:'sub_sync',value:parseFloat(d.dataset.t)});$('syncm').classList.add('hidden');
  toast('✅ Subtitles synced to this line. Press ▶ to continue.',5000);setTimeout(refresh,500)}
 catch(e){toast('❌ '+esc(e.message),6000)}};
$('osGo').onclick=osSearch;$('osQ').onkeydown=e=>{if(e.key==='Enter')osSearch()};
function osSE(){return{season:parseInt($('osS').value)||null,episode:parseInt($('osE').value)||null}}
async function osSearch(){
 const q=$('osQ').value.trim();if(!q)return;
 $('osList').innerHTML='<div class="muted"><span class="spin"></span>&nbsp; Searching…</div>';
 try{const r=await api('/api/online_search',{query:q,...osSE()});osResults=r.results;
  if(osResults.length===1)return osPick(0);
  $('osList').innerHTML=osResults.map((m,i)=>`<div data-r="${i}" style="align-items:center;justify-content:flex-start;gap:12px">${m.poster?`<img src="${esc(m.poster)}" loading="lazy" referrerpolicy="no-referrer" onerror="this.style.visibility='hidden'">`:'<img>'}<span><b>${esc(m.name)}</b> <span class="muted">${esc(m.year)} · ${m.type==='series'?'series':'film'}</span></span></div>`).join('');
 }catch(e){$('osList').innerHTML='<div class="err">'+esc(e.message)+'</div>'}
}
async function osPick(i){
 osSel=osResults[i];const se=osSE();
 if(osSel.type==='series'&&!(se.season&&se.episode)){$('osList').innerHTML='<div class="err">'+esc(osSel.name)+' is a series: fill in season (S) and episode (E) and click Search again.</div>';$('osS').focus();return}
 $('osList').innerHTML='<div class="muted"><span class="spin"></span>&nbsp; Fetching subtitles…</div>';
 try{const r=await api('/api/online_subs',{id:osSel.id,type:osSel.type,...se});osSubs=r.subs;
  const head=`<div data-back="1" class="muted">⬅ ${esc(osSel.name)}${osSel.type==='series'?' S'+se.season+'E'+se.episode:''} – choose another title</div>`;
  $('osList').innerHTML=head+(osSubs.length?osSubs.map((x,j)=>`<div data-s="${j}"><span>${esc(x.label)}</span>${x.best?'<span class="best">★ best match</span>':''}</div>`).join(''):'<div class="muted">No subtitles found for this title.</div>');
 }catch(e){$('osList').innerHTML='<div class="err">'+esc(e.message)+'</div>'}
}
$('osList').onclick=async e=>{
 const d=e.target.closest('[data-r],[data-s],[data-back]');if(!d)return;
 if(d.dataset.back){osSearch();return}
 if(d.dataset.r!==undefined){osPick(Number(d.dataset.r));return}
 const x=osSubs[Number(d.dataset.s)];
 d.innerHTML='<span><span class="spin"></span>&nbsp; Downloading…</span>';
 try{showMedia(await api('/api/add_online_sub',{url:x.url,label:x.label.split(' · ').slice(1).join(' · ')||x.label,lang:x.lang,device:$('dev').value,audio:num($('audio').value)}));
  $('osm').classList.add('hidden');
  toast(S.playing&&S.playing.state!=='IDLE'?'✅ Added. Choose them in the subtitle list to use them.':'✅ Subtitles added');
 }catch(err){d.innerHTML='<span class="err">'+esc(err.message)+'</span>'}
};
$('castBtn').onclick=async()=>{
 if(busyCast)return;busyCast=true;$('castBtn').disabled=true;$('mediaErr').textContent='';
 toast('<span class="spin"></span> Starting to cast…',0);
 const same=S.playing&&S.playing.src===M.src&&S.playing.state!=='IDLE'&&S.playing.position>3;
 const rp=(M.resume&&M.resume.pos)||0;const start=same?S.playing.position:((rp>0&&$('resume').checked)?rp:0);
 try{await api('/api/play',{device:$('dev').value,audio:num($('audio').value),sub:$('sub').value,start});
  toast('✅ Started! It can take a few seconds before the picture appears.');await refresh();
  $('player').scrollIntoView({behavior:'smooth'})}
 catch(e){$('mediaErr').textContent=e.message;$('toast').classList.add('hidden')}
 finally{busyCast=false;$('castBtn').disabled=false}
};
async function ctl(action,value){try{await api('/api/control',{action,value});setTimeout(refresh,300)}catch(e){toast('❌ '+esc(e.message),5000)}}
$('pp').onclick=()=>ctl(S.playing&&(S.playing.state==='PAUSED'||S.playing.state==='IDLE')?'play':'pause');
$('stop').onclick=()=>ctl('stop');
document.querySelectorAll('[data-skip]').forEach(b=>b.onclick=()=>ctl('skip',Number(b.dataset.skip)));
$('bar').onclick=e=>{const p=S.playing;if(!p||!p.duration)return;const r=$('bar').getBoundingClientRect();const t=(e.clientX-r.left)/r.width*p.duration;$('barFill').style.width=((e.clientX-r.left)/r.width*100)+'%';ctl('seek',t)};
$('vol').onchange=()=>ctl('volume',$('vol').value/100);
$('subToggle').onclick=()=>ctl('sub_toggle');
function showOffset(v,r){delayShown=v;$('offset').innerHTML='Delay <b>'+(v>0?'+':'')+v.toFixed(1)+' s</b>'+(r&&r!==1?' · speed '+(r*100).toFixed(2)+'%':'')}
document.querySelectorAll('[data-d]').forEach(b=>b.onclick=()=>{
 const d=Number(b.dataset.d);delayAcc=Math.round((delayAcc+d)*10)/10;showOffset(Math.round((delayShown+d)*10)/10);
 clearTimeout(delayTimer);delayTimer=setTimeout(async()=>{const v=delayAcc;delayAcc=0;delayTimer=null;if(v)await ctl('sub_delay',v)},450);
});
$('offset').onclick=()=>{clearTimeout(delayTimer);delayTimer=null;delayAcc=0;showOffset(0);ctl('sub_delay_reset')};
$('smaller').onclick=()=>ctl('sub_style',{scale:Math.round((S.settings.sub_scale-0.1)*10)/10});
$('bigger').onclick=()=>ctl('sub_style',{scale:Math.round((S.settings.sub_scale+0.1)*10)/10});
$('bg').onclick=()=>ctl('sub_style',{bg:!S.settings.sub_bg});
$('stLogin').onclick=async()=>{
 const email=$('stEmail').value.trim(),password=$('stPass').value;if(!email||!password){toast('Fill in e-mail and password.');return}
 toast('<span class="spin"></span> Linking with Stremio…',0);
 try{await api('/api/stremio_login',{email,password});$('stPass').value='';toast('✅ Stremio linked');await refresh();if(M)loadInfo()}
 catch(e){toast('❌ '+esc(e.message),6000)}
};
$('stPass').onkeydown=e=>{if(e.key==='Enter')$('stLogin').click()};
$('stLogout').onclick=async()=>{await api('/api/stremio_logout',{});await refresh();if(M)loadInfo()};
$('subLangsSave').onclick=async()=>{try{await api('/api/settings',{sub_langs:$('subLangs').value});await refresh();toast('✅ Subtitle languages saved')}catch(e){toast('⚠️ '+esc(e.message||e))}};
// collapsible cards: click a heading to fold a card; remembered per card (Settings starts folded)
document.querySelectorAll('.card[id]').forEach(c=>{
 const h=c.querySelector(':scope>.head');if(!h)return;
 const saved=localStorage.getItem('fold-'+c.id);
 if(saved!==null)c.classList.toggle('collapsed',saved==='1');
 h.addEventListener('click',e=>{if(e.target.closest('button'))return;
  const f=c.classList.toggle('collapsed');localStorage.setItem('fold-'+c.id,f?'1':'0')});
});
$('stPush').onchange=()=>api('/api/settings',{stremio_push:$('stPush').checked});
$('compat').onchange=async()=>{await api('/api/settings',{compat:$('compat').checked});if(M)loadInfo()};
$('rescan').onclick=async()=>{const ip=prompt('IP address of your Chromecast (see the Google Home app → device → ⚙ → Device information):');if(!ip)return;
 toast('<span class="spin"></span> Connecting to '+esc(ip)+'…',0);try{await api('/api/add_host',{host:ip});await refresh();toast(S.devices.length?'✅ Added':'Not found yet – is the IP address right?')}catch(e){toast('❌ '+esc(e.message))}};
$('quit').onclick=async()=>{if(!confirm('Quit SubCast? Running casts stop.'))return;try{await api('/api/quit',{})}catch(e){}document.body.innerHTML='<main><h1>SubCast has quit.</h1><p class="muted">You can close this window.</p></main>'};

// ---- built-in file browser (fallback & for phones) ----
let bResolve=null,bKind='video';
async function webBrowse(kind,path=''){
 bKind=kind;$('bTitle').textContent=kind==='sub'?'Choose a subtitle file':'Choose a video';
 $('browser').classList.remove('hidden');
 await bLoad(path);
 return new Promise(r=>bResolve=r);
}
async function bLoad(path){
 let d;try{d=await api('/api/browse?kind='+bKind+'&path='+encodeURIComponent(path))}catch(e){toast(esc(e.message));return}
 $('bPath').textContent=d.path+(d.error?'  ⚠ '+d.error:'');
 $('bPlaces').innerHTML=d.places.map(p=>`<button data-p="${esc(p.path)}">${esc(p.name)}</button>`).join('');
 const items=(d.parent?[{name:'⬆ parent folder',path:d.parent,dir:true,up:true}]:[]).concat(d.entries);
 $('bList').innerHTML=items.map(e=>`<div class="${e.up?'':e.dir?'d':'f'}" data-p="${esc(e.path)}" data-dir="${e.dir?1:0}"><span>${esc(e.name)}</span><span class="muted">${e.size?(e.size/1e9).toFixed(2)+' GB':''}</span></div>`).join('')||'<div class="muted">No videos in this folder</div>';
}
$('bPlaces').onclick=e=>{const b=e.target.closest('button');if(b)bLoad(b.dataset.p)};
$('bList').onclick=e=>{const d=e.target.closest('[data-p]');if(!d)return;if(d.dataset.dir==='1')bLoad(d.dataset.p);else{$('browser').classList.add('hidden');bResolve&&bResolve(d.dataset.p)}};
$('bClose').onclick=()=>{$('browser').classList.add('hidden');bResolve&&bResolve(null)};

refresh();setInterval(refresh,1000);
</script></body></html>"""


if __name__ == "__main__":
    main()
